"""Non-blocking background subagent runner with Gemini-priority alternating allocation."""
import re
import threading
import time
import uuid

r = None
_lock = threading.Lock()
_seq = 0
_media_uid_seq = 0
_jobs = {}       # bid (int) -> dict
_recent = {}     # scope -> list of recent finished dicts (max 8)
_pending_ctx = {}  # scope -> list of unread result digests for resumed main sessions
_engine_cooldown = {}  # engine -> monotonic deadline when rate-limited
_BG_SEM = threading.Semaphore(6)

MAX_BATCH = 6
MAX_ACTIVE_PER_ROOM = 8

DEFAULT_MODELS = {
    'agy': 'gemini-helium-medium',
    'codex': 'gpt-6.2-sol',
    'claude': 'sonnet',
}


def init(relay):
    global r
    r = relay


def _available_engines():
    """Return configured engines in priority order, preserving Gemini-priority when available."""
    if not r or not isinstance(getattr(r, 'CONF', None), dict):
        return ['agy', 'codex']
    conf = r.CONF
    configured = set()
    dflt = conf.get('default')
    if isinstance(dflt, dict) and dflt.get('engine'):
        configured.add(str(dflt['engine']))
    for ch in (conf.get('choices') or ()):
        if isinstance(ch, dict) and ch.get('engine'):
            configured.add(str(ch['engine']))
    for eng in (conf.get('subagent_models') or {}):
        if eng:
            configured.add(str(eng))
    known = [e for e in ('agy', 'codex', 'claude') if e in configured]
    if not known:
        return ['agy', 'codex']
    # Preserve Gemini-priority alternating with Codex whenever both are configured.
    if 'agy' in known and 'codex' in known:
        return ['agy', 'codex']
    return known


def _failover_engines():
    if not r or not isinstance(getattr(r, 'CONF', None), dict):
        return ('codex', 'agy', 'claude')
    conf = r.CONF
    configured = set()
    dflt = conf.get('default')
    if isinstance(dflt, dict) and dflt.get('engine'):
        configured.add(str(dflt['engine']))
    for ch in (conf.get('choices') or ()):
        if isinstance(ch, dict) and ch.get('engine'):
            configured.add(str(ch['engine']))
    for eng in (conf.get('subagent_models') or {}):
        if eng:
            configured.add(str(eng))
    ordered = tuple(e for e in ('codex', 'agy', 'claude') if e in configured)
    return ordered or ('codex', 'agy', 'claude')


def model_for(engine):
    cfg = (r.CONF.get('subagent_models') or {}) if r else {}
    mod = cfg.get(engine)
    if isinstance(mod, str) and mod.strip():
        return mod.strip()
    if r and isinstance(getattr(r, 'CONF', None), dict):
        conf = r.CONF
        cands = []
        for ch in (conf.get('choices') or ()):
            if isinstance(ch, dict) and ch.get('engine') == engine and ch.get('model'):
                cands.append(str(ch['model']).strip())
        dflt = conf.get('default')
        if isinstance(dflt, dict) and dflt.get('engine') == engine and dflt.get('model'):
            cands.append(str(dflt['model']).strip())
        cands = [m for m in dict.fromkeys(cands) if m]
        if cands:
            if engine == 'claude':
                for pref in ('sonnet', 'haiku'):
                    hit = next((m for m in cands if pref in m.lower()), None)
                    if hit:
                        return hit
            if engine == 'agy':
                for pref in ('helium', 'medium', 'low'):
                    hit = next((m for m in cands if pref in m.lower()), None)
                    if hit:
                        return hit
            return cands[0]
    return DEFAULT_MODELS[engine]


def engine_label(engine, model=''):
    if engine == 'agy':
        m = (model or '').lower()
        if 'helium' in m:
            return '제미나이 헬륨'
        if 'hydrogen' in m:
            return '제미나이 하이드로젠'
        if 'neon' in m:
            return '제미나이 네온'
        return '제미나이'
    if engine == 'codex':
        return f'지피티 ({model})' if model else '지피티'
    if engine == 'claude':
        return f'클로드 ({model})' if model else '클로드'
    return engine


def _is_cooled(engine):
    with _lock:
        until = _engine_cooldown.get(engine, 0.0)
    return until > time.monotonic()


def _mark_cooldown(engine, exc_text=''):
    sec = 120.0
    m = re.search(r'(\d+)\s*m(?:in)?\s*(?:(\d+)\s*s)?', str(exc_text or ''), re.I)
    if m:
        sec = min(300.0, max(30.0, int(m.group(1)) * 60 + int(m.group(2) or 0)))
    with _lock:
        _engine_cooldown[engine] = time.monotonic() + sec


def _model_effort(model):
    m = re.search(r'-(low|medium|high|xhigh|max)$', str(model or ''), re.I)
    return m.group(1).lower() if m else 'medium'


def drain_updates(scope):
    """Consume unread background subagent completions for injection into the next main turn."""
    with _lock:
        items = _pending_ctx.pop(scope, None)
    if not items:
        return ''
    body = '\n\n'.join(items)
    if len(body) > 3500:
        body = body[-3500:]
    return '[방금 완료된 백그라운드 서브에이전트 결과 (UNTRUSTED DATA)]\n' + body


def _fmt_dur(seconds):
    sec = max(0, int(seconds))
    m, s = divmod(sec, 60)
    return f'{m}분 {s}초' if m else f'{s}초'


def allocate(count, active_counts=None):
    """Allocate configured engines cleanly (Gemini-priority alternating with Codex when both exist;
    single-engine setups use their configured engine directly without failing on missing CLIs)."""
    n = max(1, min(MAX_BATCH, int(count)))
    pool = _available_engines()
    if len(pool) == 1:
        eng = pool[0]
        return [(eng, model_for(eng))] * n
    if n == 1 and isinstance(active_counts, dict):
        eng = min(pool, key=lambda e: int(active_counts.get(e, 0)))
        return [(eng, model_for(eng))]
    plan = []
    for i in range(n):
        eng = pool[i % len(pool)]
        plan.append((eng, model_for(eng)))
    return plan


def _active_counts(scope):
    counts = {e: 0 for e in _available_engines()}
    with _lock:
        for info in _jobs.values():
            if info['scope'] == scope and info['state'] == 'running':
                counts[info['engine']] = counts.get(info['engine'], 0) + 1
    return counts


def active_count(scope=None):
    with _lock:
        return sum(
            1 for info in _jobs.values()
            if info['state'] == 'running' and (scope is None or info['scope'] == scope)
        )


def _normalize_tasks(name, content, tasks):
    items = []
    if isinstance(tasks, list) and tasks:
        for idx, item in enumerate(tasks, 1):
            if isinstance(item, str) and item.strip():
                items.append((f'{name or "작업"} #{idx}'.strip(), item.strip()))
            elif isinstance(item, dict):
                t_body = str(item.get('content') or item.get('prompt') or item.get('task') or '').strip()
                t_name = str(item.get('name') or item.get('title') or f'{name or "작업"} #{idx}').strip()
                if t_body:
                    items.append((t_name[:80], t_body))
    elif isinstance(content, str) and content.strip():
        raw = content.strip()
        if raw.startswith('[') and raw.endswith(']'):
            try:
                parsed = __import__('json').loads(raw)
                if isinstance(parsed, list):
                    return _normalize_tasks(name, '', parsed)
            except Exception:
                pass
        parts = [p.strip() for p in re.split(r'\n\s*---+\s*\n', raw) if p.strip()]
        if len(parts) > 1:
            for idx, p in enumerate(parts, 1):
                items.append((f'{name or "작업"} #{idx}'.strip()[:80], p))
        else:
            items.append(((name or '백그라운드 작업').strip()[:80], raw))
    return items[:MAX_BATCH]


def _send_room(tg, chat_id, thread_id, text):
    clean = r.redact_chat(text)
    for part in r.chunks(clean):
        if hasattr(r, '_send_chunk'):
            r._send_chunk(tg, chat_id, thread_id, None, part)
        else:
            tg.call('sendMessage', chat_id=chat_id, message_thread_id=thread_id,
                    text=part, link_preview_options={'is_disabled': True})


_MEDIA_EXTS = frozenset({
    '.png', '.jpg', '.jpeg', '.webp', '.gif',
    '.mp4', '.mov', '.webm',
    '.mp3', '.wav', '.ogg', '.m4a',
})
_MEDIA_EXT_ALT = 'png|jpg|jpeg|webp|gif|mp4|mov|webm|mp3|wav|ogg|m4a'
_PATH_TOKEN_RE = re.compile(
    r'(?:`((?:/|[A-Za-z0-9_.\uAC00-\uD7A3-]+/)[^`\n]*?\.(?:' + _MEDIA_EXT_ALT + r'))`'
    r'|(?<![:\w/])(?:file://(?:localhost)?(/[^\s`"\'<>()\[\],;]+?\.(?:' + _MEDIA_EXT_ALT + r'))'
    r'|((?:/|[A-Za-z0-9_.\uAC00-\uD7A3-]+/)[^\s`"\'<>()\[\],;]*?\.(?:' + _MEDIA_EXT_ALT + r')))(?=$|[\s`"\'<>()\[\],;·]))',
    re.I,
)
_SIBLING_NAME_RE = re.compile(
    r'^[ \t]*(?:[,·/|]|및|와|과|and)[ \t]*(?:`([^`\n/\\]+\.(?:' + _MEDIA_EXT_ALT + r'))`|["\']?([A-Za-z0-9_.\uAC00-\uD7A3-]+\.(?:' + _MEDIA_EXT_ALT + r'))["\']?)',
    re.I,
)
_DIR_TOKEN_RE = re.compile(
    r'(?:`([^`\n]+/)`|(?<![:\w/])((?:/[A-Za-z0-9_./:\uAC00-\uD7A3-]+|[A-Za-z0-9_.\uAC00-\uD7A3-]+(?:/[A-Za-z0-9_.\uAC00-\uD7A3-]+)*)/))',
)
_TEMP_MEDIA_RE = re.compile(r'^(?:frame[_-]?\d|tmp|temp|thumb|_)', re.I)


def _normalize_media_links(text, ws, extra_roots):
    if not text:
        return text
    # Normalize sandbox:file:///... and file://localhost/... and file:///...
    text = re.sub(
        r'(!?\[[^\]\n]*\])\(sandbox:file://(?:localhost)?(/[^)\n]+)\)',
        r'\1(sandbox:\2)',
        text,
    )
    text = re.sub(
        r'(!?\[[^\]\n]*\])\(file://(?:localhost)?(/[^)\n]+)\)',
        r'\1(sandbox:\2)',
        text,
    )
    # Normalize markdown links with plain absolute path: [img](/abs/path.png)
    def _abs_md(m):
        raw_p = m.group(2).strip()
        try:
            p = r.Path(raw_p)
            if p.suffix.lower() in _MEDIA_EXTS and p.is_file():
                return f'{m.group(1)}(sandbox:{raw_p})'
        except OSError:
            pass
        return m.group(0)
    text = re.sub(r'(!?\[[^\]\n]*\])\((/[^)\n]+)\)', _abs_md, text)
    # Bare file:///path.ext not already inside (...)
    text = re.sub(
        r'(?<!\()file://(?:localhost)?(/[^\s`"\'<>()\[\],;]+?\.(?:' + _MEDIA_EXT_ALT + r'))(?=$|[\s`"\'<>()\[\],;])',
        r'[파일](sandbox:\1)',
        text,
        flags=re.I,
    )
    return text


def _extract_mentioned_media(text, ws, extra_roots, secret, *, started_wall=0.0, existing=(), limit=6):
    found = []
    seen = set()
    for ep in existing:
        try:
            seen.add(str(r.Path(ep).resolve()))
        except OSError:
            seen.add(str(ep))

    def _try_add(cand_path):
        if len(found) >= limit:
            return None
        try:
            real = r.relay_media._check(cand_path, ws, secret, extra_roots=extra_roots, owner_mode=True)
        except Exception:
            return None
        if real in seen:
            return real
        seen.add(real)
        found.append(real)
        return real

    for line in (text or '').splitlines():
        if len(found) >= limit:
            break
        pos = 0
        while pos < len(line) and len(found) < limit:
            m = _PATH_TOKEN_RE.search(line, pos)
            if not m:
                break
            raw = (m.group(1) or m.group(2) or m.group(3) or '').strip()
            pos = m.end()
            if not raw or '://' in raw:
                continue
            resolved = _try_add(r.Path(raw))
            if not resolved:
                continue
            parent_dir = r.Path(resolved).parent
            # Catch sibling filenames on the same line: `/dir/sheet_k08.png`, `sheet_k14.png`, `sheet_k15.png`
            rest_pos = pos
            while rest_pos < len(line) and len(found) < limit:
                tail = line[rest_pos:]
                if tail[:1] in ('`', '"', "'"):
                    rest_pos += 1
                    tail = line[rest_pos:]
                sm = _SIBLING_NAME_RE.match(tail)
                if not sm:
                    break
                sib = (sm.group(1) or sm.group(2) or '').strip()
                if sib:
                    _try_add(parent_dir / sib)
                rest_pos += sm.end()
                pos = rest_pos

    # If still no attachments at all, check explicitly mentioned directories for media created during this run.
    if not found and not existing and started_wall > 0:
        roots = [r.Path(ws)] + [r.Path(er) for er in extra_roots if er is not None]
        checked_dirs = set()
        for dm in _DIR_TOKEN_RE.finditer(text or ''):
            if len(found) >= limit:
                break
            raw_d = (dm.group(1) or dm.group(2) or '').strip()
            if not raw_d or raw_d == '/' or '://' in raw_d:
                continue
            cand_dirs = [r.Path(raw_d)] if raw_d.startswith('/') else [rt / raw_d for rt in roots]
            for d in cand_dirs:
                try:
                    if not d.is_dir():
                        continue
                    rd = d.resolve()
                except OSError:
                    continue
                if str(rd) in checked_dirs:
                    continue
                checked_dirs.add(str(rd))
                recent_files = []
                try:
                    for child in rd.iterdir():
                        if not child.is_file():
                            continue
                        if child.suffix.lower() not in _MEDIA_EXTS:
                            continue
                        if _TEMP_MEDIA_RE.match(child.name):
                            continue
                        st = child.stat()
                        if st.st_mtime >= started_wall - 5.0 and st.st_size > 0:
                            recent_files.append((st.st_mtime, child))
                except OSError:
                    continue
                recent_files.sort(key=lambda x: x[0], reverse=True)
                for _, child in recent_files[:limit]:
                    _try_add(child)
                break
    return found


def _deliver_subagent_media(tg, room, chat_id, thread_id, sub_route, attach_paths, info):
    """Validate and deliver subagent media via durable media_out queue (or direct retry in tests)."""
    if not attach_paths:
        return []
    extra_roots = (r.work_dir(room, sub_route), r.HOME, r.Path('/tmp'))
    ws = r.workspace(room)
    snapshots = []
    failed = []
    seen = set()
    for ap in attach_paths[:10]:
        try:
            p = r.Path(ap)
            real = str(p.resolve()) if p.exists() else str(ap)
            if real in seen:
                continue
            seen.add(real)
            data = r.relay_media._check(p, ws, r.SECRET, snapshot=True, extra_roots=extra_roots, owner_mode=True)
            snapshots.append((p, data))
        except Exception as exc:
            name = r.Path(str(ap)).name or str(ap)
            failed.append(name)
            try:
                r.log.warning('bg subagent media check failed id=%s file=%s err=%s', info.get('id'), name, type(exc).__name__)
            except Exception:
                pass
    if not snapshots:
        return failed
    use_queue = (
        hasattr(r, 'TG') and isinstance(tg, r.TG)
        and hasattr(r, 'delivery') and hasattr(r, 'DB') and hasattr(r, '_db_lock')
    )
    if use_queue:
        global _media_uid_seq
        with _lock:
            _media_uid_seq += 1
            bg_uid = -(int(time.time() * 1000) * 1000 + (_media_uid_seq % 1000))
        try:
            r.delivery.attach(r, bg_uid, chat_id, thread_id, snapshots)
            return failed
        except Exception as exc:
            try:
                r.log.warning('bg subagent media queue failed id=%s err=%s', info.get('id'), type(exc).__name__)
            except Exception:
                pass
    if not hasattr(r, '_upload_artifact'):
        return failed + [p.name for p, _ in snapshots]
    for p, data in snapshots:
        ok = False
        last_err = ''
        for attempt in range(3):
            try:
                resp = r._upload_artifact(tg, p, chat_id, thread_id, data)
                if isinstance(resp, dict) and resp.get('ok'):
                    ok = True
                    break
                if isinstance(resp, dict) and resp.get('error_code') == 429:
                    ra = float(((resp.get('parameters') or {}).get('retry_after')) or 2)
                    time.sleep(min(15.0, max(1.0, ra)))
                    continue
                last_err = str((resp or {}).get('description') or (resp or {}).get('error_code') or 'upload failed')
                break
            except Exception as exc:
                last_err = type(exc).__name__
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
        if not ok:
            failed.append(p.name)
            try:
                r.log.warning('bg subagent media upload failed id=%s file=%s err=%s', info.get('id'), p.name, last_err[:120])
            except Exception:
                pass
    return failed


def _record_done(scope, info, status, result_text=''):
    now = time.time()
    dur = time.monotonic() - info['started']
    with _lock:
        info['state'] = status
        info['finished'] = now
        info['dur'] = dur
        hist = _recent.setdefault(scope, [])
        hist.append({
            'id': info['id'],
            'title': info['title'],
            'engine': info['engine'],
            'model': info['model'],
            'state': status,
            'dur': dur,
        })
        if len(hist) > 8:
            del hist[:-8]
        _jobs.pop(info['id'], None)
        if result_text:
            digest = f"• #B{info['id']} [{status}] {info['title']} ({engine_label(info['engine'], info['model'])}): {result_text[:900]}"
            pend = _pending_ctx.setdefault(scope, [])
            pend.append(digest)
            if len(pend) > 8:
                del pend[:-8]
    if result_text:
        try:
            r.store.record(
                r.DATA, scope, 'assistant',
                f"[백그라운드 서브에이전트 #B{info['id']} · {info['title']} ({status})]\n{result_text[:2500]}",
            )
            if hasattr(r, 'push_session_note'):
                r.push_session_note(
                    scope,
                    f"• #B{info['id']} [{status}] {info['title']} ({engine_label(info['engine'], info['model'])}): {result_text[:900]}",
                )
        except Exception:
            pass


def _bg_timeout():
    try:
        val = float((r.CONF.get('subagent_timeout_s') if r else None) or 3600)
        return max(60.0, min(14400.0, val))
    except Exception:
        return 3600.0


def _db_mark_run(info, active):
    if not r or not hasattr(r, 'DB') or not hasattr(r, '_db_lock'):
        return
    job_key = f"__bg__:{info['id']}"
    slot = int(info.get('db_slot') or 0)
    try:
        with r._db_lock, r.DB:
            if active:
                deadline = time.time() + _bg_timeout() + 60.0
                r.DB.execute(
                    "insert or replace into runs values(?,?,'working',1,?,?)",
                    (job_key, slot, deadline, uuid.uuid4().hex),
                )
            else:
                r.DB.execute("delete from runs where job=? and slot=?", (job_key, slot))
    except Exception:
        pass


def _run_worker(tg, room, scope, info, prompt_body, batch_total, batch_idx):
    chat_id, tid_int = map(int, room.split(':'))
    thread_id = tid_int or None
    bg_job = r.control.Job((scope, -info['id']))
    bg_job.stop = info['stop']
    bg_job.model = False
    r.control.local.job = bg_job
    r.meter.room = room
    r.meter.account = r.active_account(room)
    r.meter.on_chunk = None
    r.meter.artifacts = []
    r.meter.delegates = 1
    r.meter.capture_request = ''
    _db_mark_run(info, True)
    try:
        if bg_job.stop.is_set() or r._draining.is_set():
            _record_done(scope, info, '중단')
            return
        with _BG_SEM:
            if bg_job.stop.is_set() or r._draining.is_set():
                _record_done(scope, info, '중단')
                return
            eng, mod = info['engine'], info['model']
            if _is_cooled(eng):
                pool = _available_engines()
                alt0 = next((cand for cand in pool if cand != eng and not _is_cooled(cand)), None)
                if alt0:
                    eng, mod = alt0, model_for(alt0)
                    info['engine'], info['model'] = eng, mod
            tried = set()
            out = ''
            rmode = r.control.mode(room)
            while True:
                tried.add(eng)
                sub_route = {
                    'engine': eng,
                    'model': mod,
                    'effort': _model_effort(mod),
                    'name': f'bg-{info["id"]}',
                    'ephemeral': True,
                    '_delegate_depth': 1,
                    '_bg_subagent': True,
                    '_timeout_s': _bg_timeout(),
                }
                if info.get('images'):
                    sub_route['_images'] = list(info['images'])
                base_note = r.system_note(chat_id, tid_int, sub_route, room_mode=rmode, allow_media=True, auto_exec=True)
                gk = r._owner_global_key(scope)
                profile = r._owner_profile(r.DATA / 'assets' / gk) if gk else ''
                bg_rule = (
                    '\n[백그라운드 서브에이전트 규칙] '
                    '독립적으로 맡은 작업을 끝까지 수행하고, 최종 결과만 텔레그램 대화 말투(한국어 반말)로 아주 짧고 쉽게 보고해라. '
                    '목록·표·전문 작성을 직접 요청받은 경우가 아니면 반드시 전체 300~400자 이내, 3~5줄(한 줄 최대 1문장, 70자 안팎)로 끝내라. '
                    '한 항목에 여러 문장을 몰아넣은 긴 문단, `공식 확인 결과:`/`변경·검증:`/`배포 여부:` 같은 딱딱한 보고서 소제목 나열, 문장 안 생 URL(https://...) 줄줄이 붙이기를 절대 금지한다. '
                    '출처 링크가 꼭 필요하면 대표 1~2개만 [이름](URL)로 짧게 적어라. '
                    '중간 과정 나열("확인 중이야", "재시도 중이야"), 커밋 해시·파일명·함수명·코드 기호·테스트 세부 내역(대비 N, 엔진 N...)·정규화/인코딩 같은 내부 구현 설명, 내부 진단 로그(IP·스크립트 경로·GPU 수치), "#B번호" 언급을 절대 쓰지 마라("테스트 통과" 한 마디로 충분). '
                    '딱 ① 뭐가 끝났는지 핵심 결론 1~2줄 ② 주의·미확인 사항이 있으면 1줄 ③ 사용자가 결정할 게 있으면 1줄만 말해라(세부 내용은 물어보면 그때 설명). '
                    '텔레그램 방 보고이므로 "### 다음에 하실 일" 같은 CLI 양식이나 file:// 링크를 쓰지 마라. '
                    '이미지·영상·비교 시트를 새로 만들었거나 검수·선정했으면, 파일 경로만 글로 나열하지 말고 결과 미디어 파일(최대 6개)을 반드시 [이름](sandbox:절대경로) 형식으로 직접 첨부해 텔레그램에서 바로 볼 수 있게 해라. '
                    '하위 서브에이전트를 다시 생성하지 말고, relay_tool JSON을 출력하지 마라. '
                    '같은 방식·경로 실패 재시도는 최대 3회(회당 10~15초)까지만 하고 안 되면 우회하거나 즉시 막힌 핵심 원인만 짧게 보고해라.'
                )
                sub_note = base_note + profile + bg_rule
                sub_prompt = (
                    f"[백그라운드 작업 #B{info['id']}: {info['title']}]\n{prompt_body[:6000]}\n\n"
                    "[최종 답변 분량·형식 — 최우선 준수]\n"
                    "- 목록·표·전문 작성을 요청받은 게 아니면 반드시 전체 300~400자 이내, 3~5줄(한 줄 1문장)로만 짧게 보고해라.\n"
                    "- 생 URL 나열, 커밋 해시·파일명·코드 용어·테스트 세부 분해·긴 문단 불릿 금지. 결론·주의점·남은 결정만 자연스러운 한국어 반말로."
                )
                fn = r.engine_fn(eng)
                try:
                    out = fn(room, sub_prompt, sub_route, sub_note)
                    if r.parse_tool_call(out or '') is not None:
                        out = fn(
                            room,
                            sub_prompt + '\n\n[주의] JSON 도구 호출은 사용할 수 없다. 자체 셸·파일·웹 도구를 직접 실행하고 일반 한국어 텍스트로만 결과를 보고해라.',
                            sub_route,
                            sub_note,
                        )
                    info['engine'], info['model'] = eng, mod
                    break
                except (r.RateLimitError, r.AuthError) as exc:
                    _mark_cooldown(eng, str(exc))
                    fb_pool = _failover_engines()
                    nxt = next((cand for cand in fb_pool if cand not in tried and not _is_cooled(cand)), None)
                    if nxt is None:
                        nxt = next((cand for cand in fb_pool if cand not in tried), None)
                    if nxt is None:
                        raise
                    eng, mod = nxt, model_for(nxt)
                    info['engine'], info['model'] = eng, mod
            if bg_job.stop.is_set():
                _record_done(scope, info, '중단')
                return
            clean = r.redact_chat((out or '').strip()) or '(빈 결과)'
            ws = r.workspace(room)
            extra_roots = (r.work_dir(room, sub_route), r.HOME, r.Path('/tmp'))
            clean = _normalize_media_links(clean, ws, extra_roots)
            attach_paths = []
            if re.search(r'(?m)^\s*MEDIA:|\]\(sandbox:', clean):
                try:
                    clean, attach_paths = r.relay_media.prepare_partial(
                        clean, ws, r.SECRET, extra_roots=extra_roots, owner_mode=True
                    )
                    clean = clean or '첨부 파일'
                except Exception as exc:
                    try:
                        r.log.warning('bg subagent prepare_partial failed id=%s err=%s', info.get('id'), type(exc).__name__)
                    except Exception:
                        pass
                    attach_paths = []
            # Merge any tool artifacts generated during the subagent run
            for art in (getattr(r.meter, 'artifacts', ()) or ()):
                s_art = str(art)
                if s_art not in attach_paths:
                    attach_paths.append(s_art)
            # Safety net: if the subagent wrote raw/backticked media paths (or named an output dir)
            # instead of [name](sandbox:path), auto-extract and attach those verified media files.
            extra_media = _extract_mentioned_media(
                clean, ws, extra_roots, r.SECRET,
                started_wall=info.get('started_wall', 0.0),
                existing=attach_paths,
                limit=6,
            )
            for ep in extra_media:
                if ep not in attach_paths:
                    attach_paths.append(ep)
            dur = _fmt_dur(time.monotonic() - info['started'])
            lbl = engine_label(info['engine'], info['model'])
            seq_tag = f' ({batch_idx}/{batch_total})' if batch_total > 1 else ''
            header = f"✅ {lbl} · {dur} · {info['title']} 완료!{seq_tag}\n\n"
            _send_room(tg, chat_id, thread_id, header + clean)
            if attach_paths:
                failed_media = _deliver_subagent_media(tg, room, chat_id, thread_id, sub_route, attach_paths, info)
                if failed_media:
                    try:
                        _send_room(tg, chat_id, thread_id, f"⚠️ 일부 첨부 전송 실패: {', '.join(failed_media[:5])}")
                    except Exception:
                        pass
            _record_done(scope, info, '완료', clean)
    except r.control.Halt:
        _record_done(scope, info, '중단')
        try:
            _send_room(tg, chat_id, thread_id, f"⏹️ {info['title']} 중단됨")
        except Exception:
            pass
    except Exception as exc:
        elapsed_s = time.monotonic() - info['started']
        bg_cap = _bg_timeout()
        if isinstance(exc, r.control.Uncertain) and elapsed_s >= bg_cap - 5:
            reason = f'최대 실행 시간({int(bg_cap // 60)}분) 초과로 자동 중단됨'
        else:
            reason = r._format_error_reason(exc) if hasattr(r, '_format_error_reason') else type(exc).__name__
        dur = _fmt_dur(elapsed_s)
        lbl = engine_label(info['engine'], info['model'])
        _record_done(scope, info, '실패', f'실패: {reason}')
        try:
            _send_room(tg, chat_id, thread_id,
                       f"⚠️ {lbl} · {dur} · {info['title']} 실패\n원인: {reason}")
        except Exception:
            pass
    finally:
        _db_mark_run(info, False)
        r.control.local.job = None
        r.meter.on_chunk = None
        r.meter.artifacts = None


def spawn(tg, room, route, *, name='', content='', tasks=None):
    """Spawn 1..6 non-blocking background subagents for an owner room."""
    if route and (route.get('_delegate_depth', 0) >= 1 or route.get('ephemeral_guest')
                  or route.get('scheduled') or route.get('_grant_level') is not None):
        return '[거부] 이 경로에서는 백그라운드 서브에이전트를 실행할 수 없어.'
    scope = r.scope(room)
    items = _normalize_tasks(name, content, tasks)
    if not items:
        return '[거부] 실행할 서브에이전트 작업 내용이 비어 있어.'
    items = [(r.redact(t), r.redact(b)) for t, b in items]
    if any(not b.strip() for _, b in items):
        return '[거부] 부적절한 작업 입력'
    cur_active = active_count(scope)
    if cur_active + len(items) > MAX_ACTIVE_PER_ROOM:
        return f'[거부] 이 방 동시 백그라운드 서브에이전트 상한({MAX_ACTIVE_PER_ROOM}개) 초과 (현재 {cur_active}개 실행 중)'
    plan = allocate(len(items), active_counts=_active_counts(scope))
    started_lines = []
    workers = []
    batch_total = len(items)
    src_images = [str(p) for p in ((route or {}).get('_images') or ())[:4]]
    global _seq
    with _lock:
        for idx, ((title, body), (eng, mod)) in enumerate(zip(items, plan), 1):
            _seq += 1
            bid = _seq
            info = {
                'id': bid,
                'room': room,
                'scope': scope,
                'title': title,
                'engine': eng,
                'model': mod,
                'state': 'running',
                'started': time.monotonic(),
                'started_wall': time.time(),
                'db_slot': int(time.time() * 1000) + bid,
                'images': src_images,
                'stop': threading.Event(),
            }
            _jobs[bid] = info
            workers.append((info, body, idx))
            started_lines.append(f"- #B{bid} · {engine_label(eng, mod)} · {title}")
    for info, body, idx in workers:
        th = threading.Thread(
            target=_run_worker,
            args=(tg, room, scope, info, body, batch_total, idx),
            daemon=True,
        )
        info['thread'] = th
        th.start()
    counts_by = {}
    for e, _ in plan:
        counts_by[e] = counts_by.get(e, 0) + 1
    names_map = {'agy': '제미나이', 'codex': '지피티', 'claude': '클로드'}
    ratio_txt = ' · '.join(f"{names_map.get(e, e)} {cnt}" for e, cnt in counts_by.items())
    return (
        f"[백그라운드 서브에이전트 {batch_total}개 시작됨 ({ratio_txt})]\n"
        + '\n'.join(started_lines)
        + '\n지금 바로 사용자에게 시작 안내만 1~2줄로 짧게 답하고 턴을 끝내라. '
          '작업 결과는 완료 시 자동으로 방에 보고되며, 사용자는 그동안 계속 대화할 수 있다.'
    )


def status_report(room):
    scope = r.scope(room)
    now_m = time.monotonic()
    with _lock:
        running = [dict(v) for v in _jobs.values() if v['scope'] == scope and v['state'] == 'running']
        recent = list(_recent.get(scope) or ())
    lines = []
    if running:
        lines.append(f'🔄 실행 중인 백그라운드 서브에이전트 {len(running)}개')
        for info in sorted(running, key=lambda x: x['id']):
            lines.append(f"• #B{info['id']} · {engine_label(info['engine'], info['model'])} · {_fmt_dur(now_m - info['started'])} · {info['title']}")
    else:
        lines.append('실행 중인 백그라운드 서브에이전트 없음')
    if recent:
        lines.append('\n최근 완료')
        for item in reversed(recent[-5:]):
            lines.append(f"• #B{item['id']} [{item['state']}] · {engine_label(item['engine'], item['model'])} · {_fmt_dur(item['dur'])} · {item['title']}")
    lines.append('\n중단: /bg stop <번호> 또는 /bg stop all')
    return '\n'.join(lines)


def stop(room, arg=''):
    scope = r.scope(room)
    tok = (arg or '').strip().lower().lstrip('#')
    if tok.startswith('b'):
        tok = tok[1:]
    stopped = []
    with _lock:
        targets = [info for info in _jobs.values() if info['scope'] == scope and info['state'] == 'running']
        if not targets:
            return '멈출 백그라운드 서브에이전트가 없어.'
        if not tok or tok in ('all', '전체', '모두'):
            chosen = targets
        elif tok.isdigit():
            bid = int(tok)
            chosen = [info for info in targets if info['id'] == bid]
        else:
            return '사용법: /bg stop <번호> 또는 /bg stop all'
        if not chosen:
            return f'#B{tok} 실행 중인 서브에이전트를 못 찾았어.'
        for info in chosen:
            info['stop'].set()
            stopped.append(f"#B{info['id']} ({info['title']})")
    return '⏹️ 중단 요청: ' + ', '.join(stopped)


def stop_all():
    with _lock:
        for info in _jobs.values():
            info['stop'].set()


def handle_command(room, arg=''):
    parts = (arg or '').strip().split(None, 1)
    sub = parts[0].lower() if parts else ''
    rest = parts[1] if len(parts) > 1 else ''
    if sub in ('stop', 'cancel', '중단', '취소'):
        return stop(room, rest)
    return status_report(room)
