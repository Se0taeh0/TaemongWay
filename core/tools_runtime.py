"""JSON tool protocol parsing, memory recall/extraction, subagent delegation, and tool execution."""
import base64
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path
import media_actions

r = None


def init(relay):
    global r
    r = relay


_TOOL_SPEC = {
    **{op: (('name',), ('query',)) for op in media_actions.CAPTURE},
    'make_video': (('content',), ('query',)),
    'save_skill': (('name', 'content'), ()),
    'save_user': (('name', 'content'), ()),
    'list': ((), ()),
    'inspect': (('name',), ()),
    'check': (('name',), ()),
    'write': (('name', 'content'), ()),
    'recall': (('query',), ()),
    'remember': (('name', 'content'), ()),
    'delegate': (('name', 'content'), ()),
    'bg_spawn': ((), ('name', 'content', 'query')),
    'gmail_search': (('query',), ()),
    'gmail_read': (('name',), ()),
    'gmail_attachment': (('name', 'query'), ('content',)),
    'notion_search': (('query',), ()),
    'notion_read': (('name',), ()),
    'notion_query': (('name',), ('query',)),
    'notion_create': (('name', 'content'), ('query',)),
    'notion_update': (('name', 'content'), ()),
    'notion_props': (('name', 'content'), ('query',)),
    'pc': (('name', 'content'), ()),
    'pc_copy': (('name', 'query', 'content'), ()),
    'web_open': (('name',), ('query',)),
    'web_free': (('query',), ()),
    'web_info': ((), ()),
    'web_read': (('name',), ('query',)),
    'web_shot': (('name',), ()),
    'web_scroll': (('name',), ('query',)),
    'web_click': (('name', 'query'), ()),
    'web_type': (('name', 'query', 'content'), ()),
    'vault_list': ((), ()),
    'web_vault': (('name',), ()),
}

_TOOL_PERM = {
    **{op: 'write' for op in media_actions.LABELS},
    'save_user': 'write', 'save_skill': 'write',
    'list': 'inspect', 'inspect': 'inspect', 'check': 'check', 'write': 'write',
    'gmail_search': 'inspect', 'gmail_read': 'inspect', 'gmail_attachment': 'inspect',
    'notion_search': 'inspect', 'notion_read': 'inspect', 'notion_query': 'inspect',
    'notion_create': 'write', 'notion_update': 'write', 'notion_props': 'write',
    'pc': 'write', 'pc_copy': 'write',
    'web_open': 'inspect', 'web_free': 'inspect', 'web_info': 'inspect', 'web_read': 'inspect', 'web_shot': 'inspect', 'web_scroll': 'inspect',
    'web_click': 'write', 'web_type': 'write',
    'vault_list': 'inspect', 'web_vault': 'write',
}

_TOOL_LABELS = {
    **media_actions.LABELS, 'save_user': '사용자 설정 저장', 'save_skill': '스킬 저장',
    'list': '파일 목록 확인', 'inspect': '파일 읽기', 'check': '파일 검사',
    'write': '파일 저장', 'recall': '기억 검색', 'remember': '기억 저장',
    'delegate': '하위 작업 실행',
    'bg_spawn': '백그라운드 서브에이전트 실행',
    'gmail_search': '메일 검색', 'gmail_read': '메일 읽기', 'gmail_attachment': '첨부파일 저장',
    'notion_search': 'Notion 검색', 'notion_read': 'Notion 읽기', 'notion_query': 'Notion 표 조회',
    'notion_create': 'Notion 생성', 'notion_update': 'Notion 수정', 'notion_props': 'Notion 속성',
    'pc': '원격 PC', 'pc_copy': '원격 파일 전송',
    'web_open': '브라우저 이동', 'web_free': '웹페이지 열기', 'web_info': '현재 페이지 확인', 'web_read': '화면 읽기', 'web_shot': '화면 캡처', 'web_scroll': '스크롤',
    'web_click': '클릭', 'web_type': '입력',
    'vault_list': '금고 목록 확인', 'web_vault': '금고 자동 로그인 입력',
}


def _valid_tool_obj(obj):
    if not isinstance(obj, dict) or 'relay_tool' not in obj:
        return None
    op = obj['relay_tool']
    if not isinstance(op, str) or op not in _TOOL_SPEC:
        return None
    if op == 'bg_spawn':
        if not set(obj) <= {'relay_tool', 'name', 'content', 'tasks', 'query'}:
            return None
        name = obj.get('name')
        if name is not None and type(name) is not str:
            return None
        content = obj.get('content')
        tasks = obj.get('tasks')
        has_content = type(content) is str and bool(content.strip())
        has_tasks = isinstance(tasks, list) and bool(tasks) and all(
            (type(it) is str and bool(it.strip()))
            or (isinstance(it, dict) and any(type(it.get(k)) is str and it.get(k).strip() for k in ('content', 'prompt', 'task')))
            for it in tasks
        )
        if not has_content and not has_tasks:
            return None
        if content is not None and type(content) is not str:
            return None
        if tasks is not None and not isinstance(tasks, list):
            return None
        return obj
    if not set(obj) <= {'relay_tool', 'name', 'content', 'query'}:
        return None
    req, opt = _TOOL_SPEC[op]
    allowed_fields = set(req) | set(opt)
    for k in ('name', 'content', 'query'):
        v = obj.get(k)
        if k in req and type(v) is not str:
            return None
        if k in opt and v is not None and type(v) is not str:
            return None
        if k not in allowed_fields and v is not None:
            return None
    return obj


def parse_tool_call(text):
    s = text.strip()
    if not s:
        return None
    m = re.fullmatch(r'```(?:json|relay-tool)?\s*\n([\s\S]*?)\n```', s)
    if m:
        s_in = m.group(1).strip()
        if s_in.startswith('{') and s_in.endswith('}'):
            try:
                return _valid_tool_obj(json.loads(s_in))
            except ValueError:
                return None
        return None
    if s.startswith('{') and s.endswith('}'):
        try:
            return _valid_tool_obj(json.loads(s))
        except ValueError:
            return None
    # Leading standalone bare JSON tool call (followed by newline + confirmation prose)
    if s.startswith('{') and '"relay_tool"' in s and s.count('"relay_tool"') == 1:
        try:
            obj, end = json.JSONDecoder().raw_decode(s)
        except ValueError:
            obj, end = None, 0
        if isinstance(obj, dict) and (not s[end:].strip() or s[end:].startswith(('\n', '\r'))):
            parsed = _valid_tool_obj(obj)
            if parsed is not None:
                return parsed
    m = re.search(r'```(?:json|relay-tool)\s*\n(\{[\s\S]*?\})\s*\n```\s*$', s)
    if m:
        preamble = s[:m.start()].rstrip('\n')
        if (not preamble or len(preamble) > 120 or '\n\n' in preamble
                or len(preamble.splitlines()) > 2 or '```' in preamble
                or any(ln.lstrip().startswith('>') for ln in preamble.splitlines())):
            return None
        try:
            return _valid_tool_obj(json.loads(m.group(1).strip()))
        except ValueError:
            return None
    # Trailing standalone bare JSON tool call (single-line or pretty-printed multi-line) after brief status text
    if s.endswith('}') and '"relay_tool"' in s and s.count('"relay_tool"') == 1:
        # Try candidate newline-anchored '{' starts from the end backwards
        for m in reversed(list(re.finditer(r'(?m)^[ \t]*\{', s))):
            cand = s[m.start():].strip()
            if '"relay_tool"' not in cand:
                continue
            preamble = s[:m.start()].strip()
            if (not preamble or len(preamble) > 600 or '```' in preamble
                    or any(ln.lstrip().startswith('>') for ln in preamble.splitlines())):
                continue
            try:
                parsed = _valid_tool_obj(json.loads(cand))
            except ValueError:
                continue
            if parsed is not None:
                return parsed
    # Standalone bare bg_spawn JSON line surrounded by brief status text (not fenced or quoted)
    if '"relay_tool"' in s and 'bg_spawn' in s and s.count('"relay_tool"') == 1 and '```' not in s:
        for m in re.finditer(r'(?m)^[ \t]*\{', s):
            if any(ln.lstrip().startswith('>') for ln in s[:m.start()].splitlines()):
                continue
            try:
                obj, end = json.JSONDecoder().raw_decode(s[m.start():])
            except ValueError:
                continue
            tail = s[m.start() + end:]
            if isinstance(obj, dict) and obj.get('relay_tool') == 'bg_spawn' and (not tail.strip() or tail.startswith(('\n', '\r'))):
                parsed = _valid_tool_obj(obj)
                if parsed is not None:
                    return parsed
    return None


def recall_memories(room, query):
    key = r.scope(room)
    query = query.strip()
    entries = []
    seen_mem_names = set()
    room_assets = r.clean_assets(key)
    room_mem = room_assets['memory']
    preferences = dict(room_assets.get('user', {}))
    for n, v in room_mem.items():
        if not r.SECRET.search(v):
            seen_mem_names.add(n)
            prefix = f'[memory:{n}] '
            entries.append((n, v, prefix, max(100, 1749 - len(prefix))))
    gkey = r._owner_global_key(key)
    if gkey:
        global_assets = r.clean_assets(gkey)
        for n, v in global_assets.get('user', {}).items():
            preferences.setdefault(n, v)
        for n, v in global_assets['memory'].items():
            if n not in seen_mem_names and not r.SECRET.search(v):
                seen_mem_names.add(n)
                prefix = f'[memory:{n}] '
                entries.append((n, v, prefix, max(100, 1749 - len(prefix))))
    for n, v in preferences.items():
        if not r.SECRET.search(v):
            prefix = f'[USER.md:{n}] '
            entries.append((n, v, prefix, 1749 - len(prefix)))
    root = r.DATA / 'assets' / key
    groot = (r.DATA / 'assets' / gkey) if gkey else None
    roots = (root, groot) if groot and groot != root else (root,)
    for filename in ('MEMORY.md', 'USER.md'):
        seen_vals = set()
        for rdir in roots:
            prepared = r._cached_asset_rows(rdir, filename)
            if prepared is not None:
                for v, _vt in prepared:
                    if v == '§' or v in seen_vals or r.SECRET.search(v):
                        continue
                    seen_vals.add(v)
                    prefix = f'[{filename}] '
                    entries.append((filename, v, prefix, max(100, 1749 - len(prefix))))
    if query:
        seen = set()
        for probe in r.memory_rank.probes(query):
            for role, body in r.store.search(r.DATA, key, probe, limit=12):
                if body not in seen and not r.SECRET.search(body):
                    seen.add(body)
                    prefix = f'[history:{role}] '
                    entries.append(('', body, prefix, min(300, max(100, 1749 - len(prefix)))))
        hits = list(r.memory_rank.rank(query, entries))
        if r.sharing(room):
            hits.extend(r.search_shared(room, query))
    else:
        hits = [prefix + body[:cap] for _, body, prefix, cap in entries]
    out_lines = []
    sz = 0
    for h in hits:
        if sz + len(h) + 1 > 1750:
            continue
        out_lines.append(h)
        sz += len(h) + 1
    return '\n'.join(out_lines) if out_lines else '(일치하는 기억 없음)'


def extract_memories(key, out, confirm_fn=None):
    saved_m = []
    saved_s = []
    policy_hints = []
    kept = []
    for ln in out.splitlines():
        m = re.match(r'^[\s>•*-]*\[(REMEMBER|TEACH):\s*([A-Za-z0-9_-]{1,48})\s*\|\s*(.+?)\s*\]\s*$', ln.strip())
        if m:
            tag_kind, name, body = m.groups()
            kind = 'skill' if tag_kind == 'TEACH' else 'memory'
            if kind == 'memory' and name.startswith('policy_'):
                if confirm_fn is not None and confirm_fn(kind, name, body):
                    try:
                        r.save_asset(key, kind, name, body)
                        saved_m.append(name)
                        continue
                    except ValueError:
                        pass
                else:
                    policy_hints.append(name)
                    continue
            else:
                try:
                    r.save_asset(key, kind, name, body)
                    (saved_s if kind == 'skill' else saved_m).append(name)
                    continue
                except ValueError:
                    pass
        kept.append(ln)
    body = '\n'.join(kept).strip()
    tags = []
    if saved_m:
        tags.append('💾 기억 저장: ' + ', '.join(saved_m))
    if saved_s:
        tags.append('📘 스킬 학습: ' + ', '.join(saved_s))
    if policy_hints:
        names = ', '.join(dict.fromkeys(policy_hints))
        tags.append(f'ℹ️ 규칙({names})은 아직 저장 안 됐어. 개인 방에서 "앞으로 이렇게 해"라고 말해 주면 저장할게.')
    if tags:
        tag = '\n'.join(tags)
        body = (body + '\n\n' + tag) if body else tag
    return body


def delegate_task(room, route, target, content):
    if route and route.get('_delegate_depth', 0) >= 1:
        return '[거부] 하위 작업 재위임 불가'
    cnt = getattr(r.meter, 'delegates', 0)
    if cnt >= 2:
        return '[거부] 한 턴당 하위 위임 상한(2회) 도달'
    content = r.redact(content)
    if not content.strip():
        return '[거부] 부적절한 위임 입력'
    cur_eng = (route or {}).get('engine', r.CONF['default']['engine'])
    if cur_eng in ('gemini', 'agy'):
        if target in ('claude', 'codex'):
            return '[거부] Gemini/Antigravity 작업에서는 GPT/Claude로 위임 불가'
        if target in ('gemini', 'agy') and target != cur_eng:
            return '[거부] Gemini와 Antigravity 경로는 자동 혼용 불가'
        sub_eng = cur_eng
    elif target == 'auto':
        sub_eng = 'codex' if cur_eng == 'claude' else 'claude'
    elif target in ('claude', 'codex', 'gemini', 'agy'):
        sub_eng = target
    else:
        return f'[거부] 지원하지 않는 하위 엔진: {target}'
    sub_models = r.CONF.get('subagent_models') or {}
    default_mod = {'claude': 'sonnet', 'codex': 'gpt-5', 'gemini': 'gemini-2.5-flash', 'agy': 'gemini-4-neon-high'}[sub_eng]
    sub_mod = sub_models.get(sub_eng) or next((c['model'] for c in r.CONF.get('choices', []) if c.get('engine') == sub_eng), default_mod)
    chat, tid = map(int, room.split(':'))
    sub_route = {'engine': sub_eng, 'model': sub_mod, 'name': 'subagent', 'ephemeral': True, '_delegate_depth': 1}
    sub_note = r.system_note(chat, tid, sub_route, room_mode=None, allow_media=False)
    sub_prompt = f'[하위 조사·분석 작업 (파일 수정·외부 실행 금지) · 1500자 이내로 핵심만 간결히 답하라]\n{r._kst_now_tag()}\n' + content[:3000]
    fn = r.engine_fn(sub_eng)
    r.meter.delegates = cnt + 1
    res = fn(room, sub_prompt, sub_route, sub_note)
    res = r.redact(res)
    return f'[{sub_eng}:{sub_mod} 결과]\n{res}'


def _browser_site_origin(name):
    sites = r.CONF.get('browser_sites', {})
    if name not in sites:
        raise KeyError(f'unknown site {name}')
    spec = sites[name]
    if name == '__free__' and isinstance(spec, dict) and spec.get('allow_free') is True:
        return 'https://free.invalid', ''
    url = spec['url'] if isinstance(spec, dict) else str(spec)
    return r.adapters.origin(url), url


def run_tool_step(tg, room, job, obj, route=None):
    out, meta = r._exec_tool_step(tg, room, job, obj, route)
    r.meter._last_tool_meta = meta
    return out


def _exec_tool_step(tg, room, job, obj, route=None):
    meta = {'tool': obj['relay_tool'], 'status': 'ok'}
    out = _run_tool_body(tg, room, job, obj, route, meta)
    return out, meta


def _confirm_full(tg, room, meta, prompt_text, *, allow_always=True):
    if len(prompt_text) > 2900:
        meta['status'] = 'denied'
        raise PermissionError('approval payload too large')
    if not allow_always:
        return r.confirm(tg, room, prompt_text, allow_always=False)
    return r.confirm(tg, room, prompt_text)


class _TurnTools:
    """Keep successful results only while a single request makes no relevant changes."""
    def __init__(self):
        self.versions = {}
        self.results = {}
        self.warned = set()

    def clear(self):
        self.versions.clear()
        self.results.clear()
        self.warned.clear()

    def observe(self, name, text):
        digest = hashlib.sha256(text.encode()).digest()
        if name in self.versions and self.versions[name] != digest:
            self.clear()
        self.versions[name] = digest

    def once(self, key, meta, compute):
        if key not in self.results:
            result = compute()
            if meta['status'] == 'ok' and result.strip():
                self.results[key] = result
                self.warned.clear()
            return result
        if key in self.warned:
            raise RuntimeError('동일한 도구 요청이 반복돼 중단했어. 최종 검증은 미완료야.')
        self.warned.add(key)
        meta['reused'] = True
        return self.results[key]


def _run_tool_body(tg, room, job, obj, route, meta):
    op = obj['relay_tool']
    if route and (route.get('_fast_chat') or route.get('scheduled') or route.get('ephemeral_guest')):
        meta['status'] = 'denied'
        return '[도구 거부] 이 경로에서는 Taemong-gateway 도구 사용 불가'
    key = r.scope(room)
    m = r.control.mode(room)
    cache = (route or {}).get('_tool_cache') or _TurnTools()
    if op not in ('check', 'inspect', 'list', 'delegate'):
        cache.clear()
    if op == 'recall':
        return r.recall_memories(room, obj['query'])
    if op == 'remember':
        if m not in ('chat', 'research', 'verify', 'develop', 'auto'):
            meta['status'] = 'denied'
            return f'[도구 거부] 현재 모드({m})에서는 remember 사용 불가'
        if obj['name'].startswith('policy_'):
            if not job or not _confirm_full(tg, room, meta, f"정책 기억 저장 [{obj['name']}]\n{obj['content']}"):
                meta['status'] = 'denied'
                return '[거절됨] 소유자가 승인을 거부함'
        r.save_asset(key, 'memory', obj['name'], obj['content'])
        return f'기억 저장 완료: {obj["name"]}'
    if op == 'delegate':
        if 'inspect' not in r.control.TOOLS.get(m, set()):
            meta['status'] = 'denied'
            return f'[도구 거부] 현재 모드({m})에서는 delegate 사용 불가'
        fingerprint = (op, m, obj['name'], hashlib.sha256(obj['content'].encode()).digest())
        def delegate():
            res = r.delegate_task(room, route, obj['name'], obj['content'])
            if res.startswith('[거부]'):
                meta['status'] = 'denied'
            return res
        return cache.once(fingerprint, meta, delegate)
    if op == 'bg_spawn':
        if 'inspect' not in r.control.TOOLS.get(m, set()):
            meta['status'] = 'denied'
            return f'[도구 거부] 현재 모드({m})에서는 bg_spawn 사용 불가'
        res = r.subagents.spawn(
            tg, room, route,
            name=obj.get('name') or '',
            content=obj.get('content') or '',
            tasks=obj.get('tasks'),
        )
        if res.startswith('[거부]'):
            meta['status'] = 'denied'
        return res
    required = _TOOL_PERM.get(op, op)
    if required not in r.control.TOOLS.get(m, set()):
        if required == 'write':
            raise PermissionError(f'{op} disallowed in current mode')
        meta['status'] = 'denied'
        return f'[도구 거부] 현재 모드({m})에서는 {op} 사용 불가'
    if op in media_actions.LABELS or op in ('save_user', 'save_skill'):
        global_key = r._owner_global_key(key)
        if not global_key:
            raise PermissionError('owner only')
        if op in media_actions.LABELS:
            return media_actions.create(r, tg, room, obj, meta)
        kind = 'user' if op == 'save_user' else 'skill'
        r.save_asset(key, kind, obj['name'], obj['content'])
        return f'저장 완료 · {obj["name"]}'
    if op in ('list', 'inspect'):
        if op == 'list':
            text = '\n'.join(r.edits.list_files(r, key)) or '(개발 디렉터리에 파일 없음)'
        else:
            text = r.edits.inspect_file(r, key, obj['name'])
        name = obj.get('name')
        cache.observe(name, text)
        return cache.once((op, name), meta, lambda: text)
    if op == 'check':
        try:
            name = obj['name']
            text = r.edits.inspect_file(r, key, name)
            cache.observe(name, text)
            return cache.once((op, name), meta, lambda: r.edits.check_text(name, text))
        except (SyntaxError, json.JSONDecodeError) as exc:
            meta['status'] = 'failed'
            return f'[구문 오류] {exc}'
        except PermissionError as exc:
            meta['status'] = 'denied'
            return f'[검사 거부] {exc}'
        except (TimeoutError, subprocess.TimeoutExpired):
            meta['status'] = 'timeout'
            return '[검사 시간 초과]'
    if op == 'write':
        if not job:
            raise PermissionError('job required for write')
        try:
            summary = r.edits.write_file(r, job, tg, room, obj['name'], obj['content'])
        except r.edits.ConflictError as exc:
            meta['status'] = 'conflict'
            return f'[버전 충돌] {exc}'
        if summary is None:
            raise r.control.Halt()
        return f'저장 완료: {obj["name"]} · {summary}'
    if r.control.managed and r.CONF.get('allow_external') is not True:
        meta['status'] = 'denied'
        return '[거부] 외부 연동 비활성 (allow_external 필요)'
    if any(r.SECRET.search(obj.get(k) or '') for k in ('name', 'content', 'query')):
        raise PermissionError('sensitive tool argument')
    if op == 'gmail_search':
        return json.dumps(r.adapters.gmail_search(obj['query']), ensure_ascii=False)
    if op == 'gmail_read':
        res = r.adapters.gmail_read(obj['name'])
        return json.dumps(res, ensure_ascii=False) if res else '(메일 없음 또는 조회 실패)'
    if op == 'gmail_attachment':
        fname = Path(obj.get('content') or f"att_{uuid.uuid4().hex[:8]}.bin").name
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', fname) or fname.startswith('.'):
            raise ValueError('invalid filename')
        dest = r.workspace(room) / fname
        sz = r.adapters.gmail_attachment(obj['name'], obj['query'], dest, r.workspace(room))
        if sz is None:
            return '(첨부파일 없음 또는 조회 실패)'
        if getattr(r.meter, 'artifacts', None) is not None:
            r.meter.artifacts.append(str(dest))
        return f'첨부 저장 완료: {dest} ({sz}B)'
    if op == 'notion_search':
        return json.dumps(r.adapters.notion_search(obj['query']), ensure_ascii=False)
    if op == 'notion_read':
        return r.adapters.notion_read(obj['name']) or '(Notion 내용 없음)'
    if op == 'notion_query':
        filt = json.loads(obj['query']) if obj.get('query') else None
        return json.dumps(r.adapters.notion_query_db(obj['name'], filt), ensure_ascii=False)
    if op == 'notion_create':
        title = (obj.get('query') or '메모')[:200]
        if not _confirm_full(tg, room, meta, f"Notion 페이지 생성 [{title}]\n{obj['content']}"):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        ok = r.adapters.notion_create(obj['name'], title, obj['content'])
        if not ok:
            meta['status'] = 'failed'
        return f'Notion 생성 완료: {title}' if ok else 'Notion 생성 실패'
    if op == 'notion_update':
        if not _confirm_full(tg, room, meta, f"Notion 블록 수정 [{obj['name']}]\n{obj['content']}"):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        ok = r.adapters.notion_update(obj['name'], obj['content'])
        if not ok:
            meta['status'] = 'failed'
        return 'Notion 수정 완료' if ok else 'Notion 수정 실패'
    if op == 'notion_props':
        props = json.loads(obj['content'])
        create = obj.get('query') == 'create'
        kind = '행 추가' if create else '속성 수정'
        if not _confirm_full(tg, room, meta, f"Notion {kind} [{obj['name']}]\n{json.dumps(props, ensure_ascii=False)}"):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        res = r.adapters.notion_add_row(obj['name'], props) if create else r.adapters.notion_update_page(obj['name'], props)
        if not res:
            meta['status'] = 'failed'
        return f'Notion {kind} 완료: {res}' if res else f'Notion {kind} 실패'
    if op == 'pc':
        if not r._owner_global_key(key) or (route and route.get('_grant_level') is not None):
            raise PermissionError('owner only')
        hosts = r.CONF.get('ssh_hosts') or {}
        if obj['name'] not in hosts:
            meta['status'] = 'denied'
            return f'[거부] 미등록 SSH 호스트: {obj["name"]}'
        if not _confirm_full(tg, room, meta, f"원격 PC [{obj['name']}] 실행:\n{obj['content']}"):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        rc, so, se = r.adapters.ssh_run(hosts[obj['name']], obj['content'])
        if rc != 0:
            meta['status'] = 'failed'
        return f'exit={rc}\n{so}' + (f'\n[stderr]\n{se}' if se else '')
    if op == 'pc_copy':
        if not r._owner_global_key(key) or (route and route.get('_grant_level') is not None):
            raise PermissionError('owner only')
        hosts = r.CONF.get('ssh_hosts') or {}
        if obj['name'] not in hosts:
            meta['status'] = 'denied'
            return f'[거부] 미등록 SSH 호스트: {obj["name"]}'
        direction, _, remote_path = obj['query'].partition(':')
        local_name = obj['content']
        if Path(local_name).is_absolute() or '..' in Path(local_name).parts:
            raise PermissionError('relative workspace path required')
        loc = (r.workspace(room) / local_name).resolve()
        if not _confirm_full(tg, room, meta, f"원격 파일 전송 [{obj['name']}] {direction}: {remote_path} <-> {local_name}"):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        rc, msg_out = r.adapters.ssh_copy(hosts[obj['name']], direction, remote_path, loc, r.workspace(room))
        if rc != 0:
            meta['status'] = 'failed'
        if rc == 0 and direction == 'get' and loc.is_file() and getattr(r.meter, 'artifacts', None) is not None:
            r.meter.artifacts.append(str(loc))
        return f'파일 전송 완료: {loc}' if rc == 0 else f'파일 전송 실패 (exit={rc}): {msg_out}'
    if op == 'vault_list':
        if not r._owner_global_key(key) or (route and route.get('_grant_level') is not None):
            raise PermissionError('owner only')
        import vault_store
        return json.dumps(vault_store.list_items(r.DATA), ensure_ascii=False)
    if op == 'web_vault':
        if not r._owner_global_key(key) or (route and route.get('_grant_level') is not None):
            raise PermissionError('owner only')
        handle = obj['name'].strip().lower()
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', handle):
            raise ValueError('invalid vault handle')
        if not _confirm_full(tg, room, meta, f'브라우저 금고 입력 [{handle}] (현재 열린 페이지 origin 일치 시에만 입력)', allow_always=False):
            meta['status'] = 'denied'
            return '[거절됨] 소유자가 승인을 거부함'
        res = r.adapters.browser_data(['vault_fill', handle, 'https://free.invalid', handle], r.CONF)
        if isinstance(res, dict):
            ok = bool(res.get('ok'))
            detail = str(res.get('message') or res.get('reason') or '')
            if not ok:
                meta['status'] = 'failed'
            return f'금고 입력 {"완료" if ok else "실패"} ({handle}): {detail}' if detail else f'금고 입력 {"완료" if ok else "실패"}: {handle}'
        ok = bool(res)
        if not ok:
            meta['status'] = 'failed'
        return f'금고 입력 {"완료 (로그인 버튼은 확인 후 클릭)" if ok else "실패 (origin 불일치·미등록 별칭 또는 입력칸 없음)"}: {handle}'
    if op.startswith('web_'):
        if not r._owner_global_key(key) or (route and route.get('_grant_level') is not None):
            raise PermissionError('owner only')
        if op == 'web_info':
            res = r.adapters.browser_data(['page_info', '__free__', 'https://free.invalid'], r.CONF)
            return json.dumps(res, ensure_ascii=False) if isinstance(res, dict) else '(페이지 정보 없음)'
        if op == 'web_free':
            exp, _ = _browser_site_origin('__free__')
            ok = r.adapters.browser_data(['open', '__free__', exp, obj['query']], r.CONF)
            return f'브라우저 자유 이동 {"완료" if ok else "실패"}: {obj["query"]}'
        exp, base_url = _browser_site_origin(obj['name'])
        if op == 'web_open':
            ok = r.adapters.browser_data(['open', obj['name'], exp], r.CONF)
            if ok and obj.get('query'):
                ok = r.adapters.browser_data(['goto', obj['name'], exp, obj['query']], r.CONF)
            return f'브라우저 열기 {"완료" if ok else "실패"}: {obj["name"]}'
        if op == 'web_read':
            res = r.adapters.browser_data(['read', obj['name'], exp], r.CONF)
            if isinstance(res, dict):
                return res.get('text', '') or '(빈 화면)'
            return '(브라우저 읽기 성공)' if res else '(브라우저 읽기 실패)'
        if op == 'web_shot':
            res = r.adapters.browser_data(['screenshot', obj['name'], exp], r.CONF)
            if isinstance(res, dict) and isinstance(res.get('image_b64'), str):
                shot = r.workspace(room) / f'{uuid.uuid4().hex}.jpg'
                shot.write_bytes(base64.b64decode(res['image_b64']))
                if getattr(r.meter, 'artifacts', None) is not None:
                    r.meter.artifacts.append(str(shot))
                return f'화면 캡처 저장: {shot}'
            return '화면 캡처 실패'
        if op == 'web_scroll':
            dy = int(obj['query']) if obj.get('query') and obj['query'].lstrip('-').isdigit() else 600
            ok = r.adapters.browser_data(['scroll', obj['name'], exp, dy], r.CONF)
            return f'스크롤 {"완료" if ok else "실패"}'
        if op == 'web_click':
            if not _confirm_full(tg, room, meta, f"브라우저 클릭 [{obj['name']}] {obj['query']}"):
                meta['status'] = 'denied'
                return '[거절됨] 소유자가 승인을 거부함'
            ok = r.adapters.browser_data(['click_sel', obj['name'], exp, obj['query']], r.CONF)
            if not ok:
                meta['status'] = 'failed'
            return f'클릭 {"완료" if ok else "실패"}'
        if op == 'web_type':
            if not _confirm_full(tg, room, meta, f"브라우저 입력 [{obj['name']}] {obj['query']}\n값: {obj['content']}"):
                meta['status'] = 'denied'
                return '[거절됨] 소유자가 승인을 거부함'
            ok = r.adapters.browser_data(['type_sel', obj['name'], exp, [obj['query'], obj['content']]], r.CONF)
            if not ok:
                meta['status'] = 'failed'
            return f'입력 {"완료" if ok else "실패"}'
    raise ValueError('unknown tool')
