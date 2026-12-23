"""Telegram progress from structured events. Never render arguments or model text."""
import inspect
import json
import os
import random
import re
import stat
import threading
import time
from pathlib import Path

_MEDIA_LINE_RE = re.compile(r'(?m)^\s*MEDIA:\S+\s*$')

_LABELS = {
    'read': '파일 읽기', 'view_file': '파일 읽기', 'read_file': '파일 읽기',
    'view_file_outline': '파일 구조 확인', 'view_code_item': '코드 확인',
    'write': '파일 저장', 'write_file': '파일 저장',
    'edit': '파일 수정', 'edit_file': '파일 수정', 'file_change': '파일 수정',
    'apply_patch': '패치 적용', 'replace_file_content': '파일 수정', 'multi_replace_file_content': '파일 수정',
    'grep': '내용 검색', 'grep_search': '내용 검색',
    'glob': '파일 검색', 'find_by_name': '파일 검색', 'list_dir': '폴더 확인',
    'web_search': '웹 검색', 'websearch': '웹 검색', 'search_web': '웹 검색',
    'webfetch': '웹페이지 읽기', 'read_url_content': '웹페이지 읽기', 'browser_subagent': '브라우저 작업',
    'agent': '하위 작업 위임', 'task': '하위 작업 위임', 'invoke_subagent': '하위 작업 위임',
    'define_subagent': '하위 에이전트 정의', 'manage_subagents': '하위 에이전트 관리',
    'collab_tool_call': '에이전트 협업', 'mcp_tool_call': '외부 도구 호출',
    'image_view': '이미지 확인', 'view_image': '이미지 확인',
    'bash': '터미널 실행', 'command_execution': '터미널 실행', 'run_command': '터미널 실행',
    'exec_command': '터미널 실행', 'tool_call': '도구 호출', 'tool_use': '도구 호출',
    'todowrite': '계획 정리', 'update_steps': '진행 단계 갱신',
    'write_stdin': '실행 결과 확인', 'manage_task': '백그라운드 작업 확인', 'ask_question': '질문 전달',
    'terminal': '터미널 실행', 'skill_view': '스킬 확인', 'skill_manage': '스킬 저장',
    'delegate_task': '하위 작업 위임', 'spawn_agent': '하위 작업 위임',
    'search_files': '내용 검색', 'web_extract': '웹페이지 읽기', 'browser_exec': '브라우저 작업',
    'vision_analyze': '이미지 확인', 'execute_code': '코드 실행', 'patch': '패치 적용',
}

_MAX_ROWS = 25
# Hermes phrase keys map only to fixed display labels. Never interpolate a tool
# name, command, path, ID or model response into a progress hint.
_HINTS = {
    'ssh': (('원격 연결', '원격 PC', '원격 파일 전송'), ('원격 작업을 진행하는 중…', '원격 응답을 기다리는 중…')),
    'ffmpeg': (('미디어 처리',), ('미디어 파일을 처리하는 중…', '영상이나 소리를 다루는 중…')),
    'service': (('서비스 관리',), ('서비스 명령을 실행하는 중…', '서비스 응답을 기다리는 중…')),
    'git': (('Git 변경 사항 확인', 'Git 실행'), ('깃 명령을 실행하는 중…', '깃 작업을 진행하는 중…')),
    'python': (('파이썬 실행',), ('파이썬 코드를 돌리는 중…', '파이썬 실행 결과를 기다리는 중…')),
    'download': (('네트워크 요청',), ('서버 응답을 기다리는 중…', '네트워크 요청을 처리하는 중…')),
    'files': (('파일 관리',), ('파일 작업을 진행하는 중…', '파일을 정리하는 중…')),
    'look': (('파일 목록 확인', '폴더 확인', '파일 검색'), ('파일 목록을 훑어보는 중…', '필요한 파일을 찾는 중…')),
    'read_file': (('파일 읽기', '코드 확인', '파일 구조 확인'), ('파일을 차근차근 읽는 중…', '파일 내용을 살펴보는 중…')),
    'write_file': (('파일 저장',), ('파일에 내용을 담는 중…', '파일을 작성하는 중…')),
    'patch': (('패치 적용', '파일 수정'), ('고칠 곳을 손보는 중…', '파일을 수정하는 중…')),
    'search_files': (('내용 검색',), ('필요한 부분을 찾아보는 중…', '파일 속을 검색하는 중…')),
    'web_search': (('웹 검색',), ('웹에서 자료를 찾는 중…', '검색 결과를 살펴보는 중…')),
    'web_extract': (('웹페이지 읽기', '화면 읽기'), ('웹페이지를 읽는 중…', '페이지 내용을 살펴보는 중…')),
    'browser_exec': (('브라우저 작업', '브라우저 이동', '웹페이지 열기'), ('브라우저에서 작업하는 중…', '웹페이지를 확인하는 중…')),
    'vision_analyze': (('이미지 확인',), ('이미지를 살펴보는 중…', '그림을 들여다보는 중…')),
    'skill': (('스킬 확인', '스킬 저장'), ('스킬을 살펴보는 중…', '스킬 내용을 확인하는 중…')),
    'delegate_task': (('하위 작업 위임', '하위 작업 실행', '에이전트 협업'), ('일을 나눠서 처리하는 중…', '다른 에이전트와 작업하는 중…')),
    'execute_code': (('코드 실행',), ('코드를 실행하는 중…', '실행 결과를 기다리는 중…')),
    'terminal': (('터미널 실행',), ('터미널 명령을 실행하는 중…', '명령이 끝나길 기다리는 중…')),
    'test': (('테스트 실행',), ('테스트를 돌려 보는 중…', '테스트 결과를 기다리는 중…')),
    'tool': (('도구 실행', '도구 호출', '외부 도구 호출', '계획 정리', '진행 단계 갱신', '실행 결과 확인', '백그라운드 작업 확인'), ('도구를 돌리고 결과를 확인하는 중…', '도구 응답을 기다리는 중…')),
    'memory': (('기억 검색', '기억 저장', '사용자 설정 저장'), ('기억 노트를 뒤져보는 중…', '필요한 기억을 챙기는 중…')),
    'clarify': (('질문 전달',), ('핵심만 정리해서 물어보는 중…', '질문을 다듬는 중…')),
    'manage_connections': (('메일 검색', '메일 읽기', 'Notion 검색', 'Notion 읽기', 'Notion 생성', 'Notion 수정'), ('외부 연결을 확인하는 중…', '연동된 서비스에서 자료를 가져오는 중…')),
    'text_to_speech': (('음성 생성',), ('목소리로 읽어줄 문장을 다듬는 중…', '음성 파일을 만드는 중…')),
    'other': (('기타 작업',), ('차근차근 정리하는 중…', '답변을 가다듬는 중…')),
}
_HINT_KEYS = {title: key for key, (titles, _) in _HINTS.items() for title in titles}


def _phrase_overrides(path):
    """Take one bounded snapshot per card. A weekly refresh affects the next card."""
    if path is None:
        return {}
    try:
        path = Path(path)
        if path.name != 'phrases.json' or path.resolve() != path:
            return {}
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
            meta = os.fstat(src.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o022:
                return {}
            data = src.read(131073)
        if len(data) > 131072:
            return {}
        obj = json.loads(data)
    except (OSError, RuntimeError, ValueError):
        return {}
    groups = obj.get('phrases') if isinstance(obj, dict) else None
    if not isinstance(groups, dict):
        return {}
    accepted = {}
    for key, choices in groups.items():
        if key not in _HINTS or not isinstance(choices, list):
            continue
        safe = tuple(dict.fromkeys(s.strip() for s in choices if isinstance(s, str)
                                  and re.fullmatch(r'[가-힣][가-힣 ,!?]{6,43}…', s.strip())))
        if len(safe) >= 7:
            accepted[key] = safe
    return accepted


def label(name, command=''):
    name = str(name).lower().rsplit('__', 1)[-1]
    if name in ('bash', 'command_execution', 'run_command', 'exec_command', 'terminal'):
        for pattern, title in (
            (r'pytest|unittest|offline\.sh|npm test', '테스트 실행'),
            (r'codex|claude|agy', '하위 작업 위임'),
            (r'ssh|scp|sftp', '원격 연결'), (r'ffmpeg|ffprobe', '미디어 처리'),
            (r'systemctl|journalctl', '서비스 관리'),
            (r'git (?:status|diff|log)', 'Git 변경 사항 확인'),
            (r'git', 'Git 실행'), (r'curl|wget', '네트워크 요청'),
            (r'cp|mv|rm|copy-item|move-item', '파일 관리'),
            (r'rg|grep', '내용 검색'), (r'ls|find', '파일 목록 확인'),
            (r'cat|sed|head|tail', '파일 읽기'), (r'python3?', '파이썬 실행'),
        ):
            if re.search(r'(?<![\w-])(?:' + pattern + r')(?![\w-])', str(command)[:4096], re.I):
                return title + ' (터미널)'
    return _LABELS.get(name, '도구 실행')


def elapsed(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return (f'{minutes}분 ' if minutes else '') + f'{seconds}초'


class WorkCard:
    def __init__(self, update, tick_s=3.5, is_flooded=None, phrase_file=None):
        self.start = time.monotonic()
        self.update = update
        self.tick_s = max(0.5, float(tick_s))
        self.is_flooded = is_flooded
        self.rows = {}
        self._phrases = _phrase_overrides(phrase_file)
        self._seed = random.getrandbits(32)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.worker = None
        self.round = 0
        self.phase = ''
        self.waiting = None
        self._last_sent = ''
        self._fail_streak = 0
        if update:
            self.worker = threading.Thread(target=self._tick, daemon=True)
            self.worker.start()

    def _tick(self):
        wait_s = self.tick_s
        while not self.stop.wait(wait_s):
            if self.stop.is_set():
                break
            if self.is_flooded and self.is_flooded():
                self._fail_streak = min(self._fail_streak + 1, 4)
                wait_s = min(60.0, self.tick_s * (2 ** self._fail_streak))
                continue
            text = self.render()
            if text != self._last_sent:
                try:
                    ok = self.update(text)
                except Exception:
                    ok = False
                if ok is False:
                    self._fail_streak = min(self._fail_streak + 1, 4)
                    wait_s = min(60.0, self.tick_s * (2 ** self._fail_streak))
                else:
                    self._last_sent = text
                    self._fail_streak = 0
                    wait_s = self.tick_s

    def close(self, status):
        self.stop.set()
        if self.worker:
            self.worker.join()
        return self.render(status)

    def record(self, key, title, result=None):
        now = time.monotonic()
        first_tool = False
        with self.lock:
            is_new = key not in self.rows
            if is_new:
                self.rows[key] = (title, None if result else now, None, None)
                first_tool = len(self.rows) == 1
            if result:
                title, start, end, prev = self.rows[key]
                if end is None:
                    self.rows[key] = (title, start, now, result)
        if first_tool and self.update and not self.stop.is_set() and getattr(self, 'on_first_tool', None):
            try:
                self.on_first_tool(self.render())
            except Exception:
                pass

    def event(self, ev):
        kind = ev.get('type')
        item = ev.get('item')
        if isinstance(item, dict) and kind in ('item.started', 'item.updated', 'item.completed'):
            name = item.get('type')
            if name in _LABELS and item.get('id') is not None:
                failed = item.get('status') in ('failed','error') or bool(item.get('exit_code'))
                title = label(item.get('tool') or name, item.get('command'))
                if title == '도구 실행':
                    title = label(name)
                self.record((self.round, 'codex', item['id']), title,
                            ('실패' if failed else '완료') if kind == 'item.completed' else None)
        msg = ev.get('message')
        if isinstance(msg, dict) and isinstance(msg.get('content'), list):
            for part in msg['content']:
                if not isinstance(part, dict):
                    continue
                if part.get('type') == 'tool_use' and part.get('id'):
                    args = part.get('input')
                    command = args.get('command') if isinstance(args, dict) else ''
                    self.record((self.round, 'claude', part['id']), label(part.get('name'), command))
                elif part.get('type') == 'tool_result':
                    key = (self.round, 'claude', part.get('tool_use_id'))
                    if key in self.rows:
                        self.record(key, '', '실패' if part.get('is_error') else '완료')
        step = ev.get('step_update')
        if isinstance(step, dict) and step.get('step_index') is not None:
            name = step.get('tool_name') or step.get('step_type')
            key = (self.round, 'agy', step['step_index'])
            if step.get('tool_name') or name in _LABELS or key in self.rows:
                result = {'DONE':'완료', 'FAILED':'실패', 'ERROR':'실패', 'CANCELLED':'중단'}.get(step.get('state'))
                self.record(key, label(name), result)

    def render(self, status=None):
        now = time.monotonic()
        state = '⏳ 작업 중' if not status else ('✅ 끝' if status == '전송 완료' else '⚠️ ' + status)
        with self.lock:
            rows = list(self.rows.values())
        header = f'{state} · ⏱ {elapsed(now-self.start)} · 도구 {len(rows)}회'
        if self.phase and not status:
            header += ' · ' + self.phase
        waiting = self.waiting() if getattr(self, 'waiting', None) and not status else 0
        if waiting:
            header += f' · 앞 작업 진행 중, {waiting}개 대기'
        lines = []
        size = len(header)
        total = len(rows)
        if not rows:
            idle_choices = self._phrases.get('other', _HINTS['other'][1])
            idle_line = '· ' + random.Random(self._seed).choice(idle_choices)
            lines.append(idle_line)
        for index, (title, start, end, result) in enumerate(reversed(rows), 1):
            if index > _MAX_ROWS:
                lines.append(f'… 이전 {total-len(lines)}건 생략')
                break
            row_num = total - index + 1
            key = _HINT_KEYS.get(title.removesuffix(' (터미널)')) or 'tool'
            choices = self._phrases.get(key, _HINTS[key][1])
            phrase = random.Random(self._seed + row_num).choice(choices)
            if (not status and not result) or result == '완료':
                shown = phrase
            else:
                st_label = result or ('결과 미확인' if status else '진행 중')
                shown = f'{phrase} · {st_label}'
            line = f'· {shown}'
            size += len(line) + 1
            if size > 3700:
                lines.append(f'… 이전 {total-len(lines)}건 생략')
                break
            lines.append(line)
        return '\n'.join([header, *reversed(lines)])


class DeferredCard:
    """Delays creating a Telegram work card until delay_s elapses or a tool event arrives."""
    def __init__(self, send_fn, edit_fn, delay_s=1.5, skip_fn=None, late_close_fn=None):
        self.send_fn = send_fn
        self.edit_fn = edit_fn
        self.delay_s = max(0.0, float(delay_s))
        self.skip_fn = skip_fn
        self.late_close_fn = late_close_fn
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.mid = None
        self.closed = False
        self._creating = False
        self._timer = None
        self._final_label = None

    def start(self, initial_label_fn):
        if self.delay_s <= 0:
            if not (self.skip_fn and self.skip_fn()):
                self.ensure(initial_label_fn())
            return
        def _wait():
            if not self.stop.wait(self.delay_s):
                if self.skip_fn and self.skip_fn():
                    return
                self.ensure(initial_label_fn())
        self._timer = threading.Thread(target=_wait, daemon=True)
        self._timer.start()

    def ensure(self, label):
        with self.lock:
            if self.closed or self.mid is not None or self._creating:
                return self.mid
            self._creating = True
        mid = None
        try:
            mid = self.send_fn(label)
        finally:
            late = False
            final_label = None
            with self.lock:
                self._creating = False
                if mid is not None:
                    self.mid = mid
                if self.closed and mid is not None:
                    late = True
                    final_label = self._final_label
            if late and self.late_close_fn:
                try:
                    if final_label is not None and _accepts_two_args(self.late_close_fn):
                        self.late_close_fn(mid, final_label)
                    else:
                        self.late_close_fn(mid)
                except Exception:
                    pass
        return mid

    def update(self, label):
        with self.lock:
            if self.closed:
                return True
            mid = self.mid
            creating = self._creating
        if mid is None:
            if creating:
                return True
            if self.skip_fn and self.skip_fn():
                return True
            return bool(self.ensure(label))
        return bool(self.edit_fn(mid, label))

    def close(self, final_label=None):
        self.stop.set()
        with self.lock:
            self.closed = True
            if final_label is not None:
                self._final_label = final_label
            return self.mid


def _accepts_two_args(fn):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    pos = 0
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            pos += 1
            if pos >= 2:
                return True
    return False


class DraftStreamer:
    """Throttled, secret/tool-safe progressive text streamer for Telegram."""
    def __init__(self, send_fn, edit_fn, delete_fn, is_unsafe_fn=None, throttle_s=0.55, min_chars=8, async_flush=False, adaptive=False, interval_fn=None):
        self.send_fn = send_fn
        self.edit_fn = edit_fn
        self.delete_fn = delete_fn
        self.is_unsafe_fn = is_unsafe_fn or (lambda _s: False)
        self.throttle_s = max(0.05 if not async_flush else 0.15, float(throttle_s)) if throttle_s else 0.0
        self.min_chars = max(1, int(min_chars))
        self.async_flush = bool(async_flush)
        self.adaptive = bool(adaptive)
        self.interval_fn = interval_fn
        self.lock = threading.Lock()
        self._flush_cond = threading.Condition(self.lock)
        self._pending_preview = None
        self._dirty = False
        self._force = False
        self._flush_count = 0
        self._flushing = False
        self._timed_out = False
        self._worker = None
        self.buf = []
        self._buf_len = 0
        self.full_override = None
        self.mid = None
        self.closed = False
        self._aborted = False
        self.suppressed = False
        self.last_flush = 0.0
        self.last_sent = ''
        self._round_gen = 0
        self._seal_inflight = {}
        self._last_sealed = ''
        self._sealing = 0
        self._seal_lock = threading.Lock()
        self._keep_partial = False

    def _current_interval_locked(self):
        if self.interval_fn is not None:
            try:
                iv = self.interval_fn()
            except Exception:
                iv = self.throttle_s
            if iv is None:
                return None
            return max(self.throttle_s, float(iv))
        if self.adaptive and self._flush_count >= 14:
            return min(0.95, max(self.throttle_s * 1.8, 0.75))
        return self.throttle_s

    def _safe_commit(self, raw, *, min_len=None):
        s = (raw or '').strip()
        need = self.min_chars if min_len is None else min_len
        if len(s) < need:
            return None
        if (s.startswith(('{', '```json', '```relay-tool'))
                or '"relay_tool"' in s or _MEDIA_LINE_RE.search(s) or '[[audio_as_voice]]' in s
                or '[REMEMBER:' in s or '[TEACH:' in s or 'sandbox:' in s):
            return None
        if self.is_unsafe_fn(s):
            return None
        if len(s) > 3800:
            s = s[:3800] + '…'
        return s

    def seal_round(self):
        """Preserve any safe intermediate text before a tool call instead of deleting it."""
        action = None
        with self._flush_cond:
            if self.closed:
                return
            raw = self._current_text_locked().strip()
            old_mid = self.mid
            flushing = self._flushing
            suppressed = self.suppressed
            gen = self._round_gen
            min_len = 2 if (old_mid is not None or flushing) else self.min_chars
            clean = None if suppressed else self._safe_commit(raw, min_len=min_len)
            if clean and clean == self._last_sealed and old_mid is None and not flushing:
                clean = None
            self.buf.clear()
            self._buf_len = 0
            self.full_override = None
            self.suppressed = False
            self._pending_preview = None
            self._dirty = False
            self._force = False
            self._round_gen += 1
            self.last_sent = ''
            self.last_flush = 0.0
            self._flush_count = 0
            self.mid = None
            if old_mid is not None:
                if clean:
                    self._last_sealed = clean
                    self._sealing += 1
                    action = ('edit', old_mid, clean, flushing)
                else:
                    action = ('delete', old_mid, None, flushing)
            elif flushing:
                self._seal_inflight[gen] = clean
                if clean:
                    self._last_sealed = clean
            elif clean:
                self._last_sealed = clean
                self._sealing += 1
                action = ('send', None, clean, False)
        if action is None:
            return
        kind, m, txt, fl = action

        def _run_seal():
            try:
                if fl:
                    deadline = time.monotonic() + 30.0
                    with self._flush_cond:
                        while self._flushing:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            self._flush_cond.wait(timeout=rem)
                with self._seal_lock:
                    if kind == 'edit':
                        self.edit_fn(m, txt)
                    elif kind == 'send':
                        self.send_fn(txt)
                    elif kind == 'delete':
                        self.delete_fn(m)
            except Exception:
                pass
            finally:
                if kind in ('edit', 'send'):
                    with self._flush_cond:
                        self._sealing = max(0, self._sealing - 1)
                        self._flush_cond.notify_all()

        if self.async_flush:
            threading.Thread(target=_run_seal, daemon=True).start()
        else:
            _run_seal()

    def reset_round(self, *, drop_mid=False):
        old_mid = None
        flushing = False
        with self._flush_cond:
            self.buf.clear()
            self._buf_len = 0
            self.full_override = None
            self.suppressed = False
            self._pending_preview = None
            self._dirty = False
            self._force = False
            if drop_mid:
                self._seal_inflight.pop(self._round_gen, None)
                self._round_gen += 1
                self.last_sent = ''
                self.last_flush = 0.0
                self._flush_count = 0
                old_mid = self.mid
                self.mid = None
                flushing = self._flushing
        if old_mid is not None:
            def _drop(m=old_mid, fl=flushing):
                if fl:
                    self._delete_after_flush(m)
                else:
                    try:
                        self.delete_fn(m)
                    except Exception:
                        pass
            threading.Thread(target=_drop, daemon=True).start()

    def _current_text_locked(self):
        if self.full_override is not None:
            return self.full_override
        return ''.join(self.buf)

    def _safe_preview(self, raw):
        s = raw.strip()
        if len(s) < self.min_chars:
            return None
        if (s.startswith('{') or s.startswith('```json') or s.startswith('```relay-tool')
                or '"relay_tool"' in s or _MEDIA_LINE_RE.search(s) or '[[audio_as_voice]]' in s
                or '[REMEMBER:' in s or '[TEACH:' in s):
            return None
        if self.is_unsafe_fn(s):
            return None
        if len(s) > 3800:
            s = s[:3800] + '…'
        return s + ' ▍'

    def _flush_loop(self):
        try:
            while True:
                with self._flush_cond:
                    while not self.closed and not self._dirty:
                        if not self._flush_cond.wait(timeout=30.0):
                            if not self._dirty:
                                return
                    if self.closed or not self._dirty:
                        return
                    if not self._force:
                        interval = self._current_interval_locked()
                        if interval is None:
                            # Rate budget reserved for finalize(); pause intermediate edits cleanly.
                            self._flush_cond.wait(timeout=1.0)
                            continue
                        if self.last_flush:
                            wait = interval - (time.monotonic() - self.last_flush)
                            if wait > 0:
                                self._flush_cond.wait(timeout=wait)
                                continue
                    if self.closed or self.suppressed:
                        self._dirty = False
                        self._force = False
                        continue
                    raw = self._current_text_locked()
                    if self.is_unsafe_fn(raw) or '"relay_tool"' in raw or _MEDIA_LINE_RE.search(raw) or '[[audio_as_voice]]' in raw:
                        self.suppressed = True
                        self._dirty = False
                        self._force = False
                        continue
                    preview = self._safe_preview(raw)
                    self._dirty = False
                    self._force = False
                    if not preview or preview == self.last_sent:
                        continue
                    started = time.monotonic()
                    mid_to_edit = self.mid
                    gen = self._round_gen
                    self._flushing = True
                ok = False
                try:
                    if mid_to_edit is None:
                        new_mid = self.send_fn(preview)
                        late_action = None
                        with self._flush_cond:
                            if self._aborted:
                                seal_txt = self._seal_inflight.pop(gen, None)
                                if new_mid is not None:
                                    if self._keep_partial and seal_txt:
                                        late_action = ('edit', new_mid, seal_txt)
                                    else:
                                        late_action = ('delete', new_mid, None)
                            elif self._round_gen != gen:
                                seal_txt = self._seal_inflight.pop(gen, None)
                                if new_mid is not None:
                                    if seal_txt:
                                        late_action = ('edit', new_mid, seal_txt)
                                    else:
                                        late_action = ('delete', new_mid, None)
                            elif new_mid is not None:
                                self.mid = new_mid
                                self.last_sent = preview
                                self._flush_count += 1
                                ok = True
                        if late_action is not None:
                            kind, lm, ltxt = late_action
                            try:
                                with self._seal_lock:
                                    if kind == 'edit':
                                        self.edit_fn(lm, ltxt)
                                    else:
                                        self.delete_fn(lm)
                            except Exception:
                                pass
                    else:
                        ok = bool(self.edit_fn(mid_to_edit, preview))
                        if ok:
                            with self._flush_cond:
                                if self._round_gen == gen:
                                    self.last_sent = preview
                                    self._flush_count += 1
                except Exception:
                    ok = False
                finally:
                    finished = time.monotonic()
                    with self._flush_cond:
                        if ok:
                            # Keep steady cadence, and ensure at least a short breath after slow RTTs.
                            iv = self._current_interval_locked() or self.throttle_s
                            self.last_flush = max(started, finished - max(0.0, iv - 0.18))
                        elif not self.closed and self._round_gen == gen:
                            # Failed/flooded edit: back off slightly and keep dirty to retry later.
                            self.last_flush = finished + 0.8
                            self._dirty = True
                        self._flushing = False
                        self._flush_cond.notify_all()
        finally:
            with self._flush_cond:
                if self._worker is threading.current_thread():
                    self._worker = None

    def feed(self, ev):
        if not isinstance(ev, dict):
            return
        delta = None
        override = None
        force_flush = False
        su = ev.get('step_update')
        if isinstance(su, dict):
            if su.get('step_type') == 'agent_response' and isinstance(su.get('text_delta'), str):
                delta = su['text_delta']
            elif su.get('tool_name'):
                self.seal_round()
                return
        elif ev.get('type') == 'stream_event' and isinstance(ev.get('event'), dict):
            se = ev['event']
            if se.get('type') == 'content_block_start' and (se.get('content_block') or {}).get('type') == 'tool_use':
                self.seal_round()
                return
            if se.get('type') in ('content_block_stop', 'message_stop'):
                force_flush = True
            elif isinstance(se.get('delta'), dict) and isinstance(se['delta'].get('text'), str):
                delta = se['delta']['text']
        elif ev.get('type') == 'content_block_start' and (ev.get('content_block') or {}).get('type') == 'tool_use':
            self.seal_round()
            return
        elif ev.get('type') in ('content_block_stop', 'message_stop'):
            force_flush = True
        elif ev.get('type') == 'assistant' and isinstance(ev.get('message'), dict):
            blocks = ev['message'].get('content')
            if isinstance(blocks, list) and any(isinstance(b, dict) and b.get('type') == 'tool_use' for b in blocks):
                txt = ''.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))
                if txt:
                    with self._flush_cond:
                        if not self.closed and not self.suppressed:
                            self.full_override = txt
                self.seal_round()
                return
            if isinstance(blocks, list):
                txt = ''.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))
                if txt:
                    override = txt
                    force_flush = True
        elif isinstance(ev.get('delta'), dict) and isinstance(ev['delta'].get('text'), str):
            delta = ev['delta']['text']
        elif ev.get('type') in ('item.started', 'item.updated', 'item.completed') and isinstance(ev.get('item'), dict):
            it = ev['item']
            if it.get('type') in ('command_execution', 'file_change', 'mcp_tool_call', 'web_search', 'collab_tool_call'):
                self.seal_round()
                return
            if (ev.get('type') == 'item.completed'
                    and it.get('type') == 'agent_message'
                    and it.get('phase') == 'commentary'
                    and isinstance(it.get('text'), str)
                    and it['text'].strip()):
                with self._flush_cond:
                    if not self.closed and not self.suppressed:
                        self.full_override = it['text']
                self.seal_round()
                return
            if (ev.get('type') in ('item.updated', 'item.completed')
                    and it.get('type') == 'agent_message'
                    and it.get('phase') != 'commentary'
                    and isinstance(it.get('text'), str)):
                override = it['text']
                if ev.get('type') == 'item.completed':
                    force_flush = True
        if delta is None and override is None and not force_flush:
            return
        preview = None
        mid_to_edit = None
        now = time.monotonic()
        with self._flush_cond:
            if self.closed or self.suppressed:
                return
            if override is not None:
                self.full_override = override
                cur_len = len(override)
            elif delta is not None:
                self.buf.append(delta)
                self._buf_len += len(delta)
                cur_len = self._buf_len
            else:
                cur_len = len(self.full_override) if self.full_override is not None else self._buf_len
            if cur_len < self.min_chars:
                return
            if self.async_flush:
                raw = self._current_text_locked()
                if self.is_unsafe_fn(raw) or '"relay_tool"' in raw or _MEDIA_LINE_RE.search(raw) or '[[audio_as_voice]]' in raw:
                    self.suppressed = True
                    return
                self._dirty = True
                # Avoid firing a wasted '▍' edit right before finalize() on block/message stop.
                if self._worker is None or not self._worker.is_alive():
                    self._worker = threading.Thread(target=self._flush_loop, daemon=True)
                    self._worker.start()
                self._flush_cond.notify_all()
                return
            if not force_flush and self.last_flush and (now - self.last_flush) < self.throttle_s:
                return
            raw = self._current_text_locked()
            if self.is_unsafe_fn(raw) or '"relay_tool"' in raw or _MEDIA_LINE_RE.search(raw) or '[[audio_as_voice]]' in raw:
                self.suppressed = True
                return
            cand = self._safe_preview(raw)
            if not cand or cand == self.last_sent:
                return
            self.last_flush = now
            self.last_sent = cand
            preview = cand
            mid_to_edit = self.mid
            gen = self._round_gen
        if mid_to_edit is None:
            new_mid = self.send_fn(preview)
            with self.lock:
                if self.closed or self._round_gen != gen:
                    if new_mid is not None:
                        self.delete_fn(new_mid)
                    return
                self.mid = new_mid
        else:
            self.edit_fn(mid_to_edit, preview)

    def _close_and_wait_locked(self):
        self.closed = True
        self._pending_preview = None
        self._dirty = False
        self._force = False
        self._flush_cond.notify_all()
        deadline = time.monotonic() + 5.5
        while self._flushing or self._sealing > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._timed_out = bool(self._flushing)
                break
            self._flush_cond.wait(timeout=rem)

    def _delete_after_flush(self, mid):
        deadline = time.monotonic() + 30.0
        with self._flush_cond:
            while self._flushing:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._flush_cond.wait(timeout=rem)
        try:
            self.delete_fn(mid)
        except Exception:
            pass

    def _seal_after_flush(self, mid, text):
        deadline = time.monotonic() + 30.0
        with self._flush_cond:
            while self._flushing:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._flush_cond.wait(timeout=rem)
        try:
            with self._seal_lock:
                self.edit_fn(mid, text)
        except Exception:
            pass

    def finalize(self, final_text, can_edit_in_place=True, html_len_fn=None):
        with self._flush_cond:
            self._close_and_wait_locked()
            mid = self.mid
            self.mid = None  # final message no longer belongs to the draft
            timed_out = self._timed_out
        if mid is None:
            return False
        if timed_out:
            threading.Thread(target=self._delete_after_flush, args=(mid,), daemon=True).start()
            return False
        eff_len = html_len_fn(final_text) if html_len_fn else len(final_text or '')
        if (can_edit_in_place and final_text and eff_len <= 4050
                and not _MEDIA_LINE_RE.search(final_text) and '[[audio_as_voice]]' not in final_text):
            if self.edit_fn(mid, final_text):
                return True
        if self.async_flush:
            threading.Thread(target=self.delete_fn, args=(mid,), daemon=True).start()
        else:
            self.delete_fn(mid)
        return False

    def abort(self, *, keep_partial=False):
        with self._flush_cond:
            raw = self._current_text_locked().strip()
            clean = None if (not keep_partial or self.suppressed) else self._safe_commit(raw, min_len=2)
            self._aborted = True
            self._keep_partial = bool(clean)
            if clean and self._flushing and self.mid is None:
                self._seal_inflight[self._round_gen] = clean
            self._close_and_wait_locked()
            mid = self.mid
            self.mid = None
            timed_out = self._timed_out
        if mid is not None:
            if clean:
                if timed_out:
                    threading.Thread(target=self._seal_after_flush, args=(mid, clean), daemon=True).start()
                elif self.async_flush:
                    def _seal_now(m=mid, txt=clean):
                        try:
                            with self._seal_lock:
                                self.edit_fn(m, txt)
                        except Exception:
                            pass
                    threading.Thread(target=_seal_now, daemon=True).start()
                else:
                    try:
                        with self._seal_lock:
                            self.edit_fn(mid, clean)
                    except Exception:
                        pass
            elif timed_out:
                threading.Thread(target=self._delete_after_flush, args=(mid,), daemon=True).start()
            elif self.async_flush:
                threading.Thread(target=self.delete_fn, args=(mid,), daemon=True).start()
            else:
                self.delete_fn(mid)


class ProgressMessages:
    """Publish complete progress notes. Final text belongs to delivery alone."""
    def __init__(self, send):
        self.send = send
        self.closed = False
        self.last = None
        self.reset_round()

    def reset_round(self):
        self.parts = []
        self.item_id = None

    def abort(self):
        self.closed = True
        self.reset_round()

    def publish(self):
        text = ''.join(self.parts).strip()
        self.reset_round()
        if not text or text == self.last or len(text) > 3800:
            return
        if (text.startswith(('{', '```json', '```relay-tool')) or
                any(tag in text for tag in ('"relay_tool"', '[[audio_as_voice]]',
                                             '[REMEMBER:', '[TEACH:', 'sandbox:')) or
                _MEDIA_LINE_RE.search(text)):
            return
        if self.send(text) is not None:
            self.last = text

    def feed(self, ev):
        if self.closed or not isinstance(ev, dict):
            return
        kind = ev.get('type')
        item = ev.get('item')
        if isinstance(item, dict) and kind in ('item.started', 'item.completed'):
            if item.get('type') == 'agent_message':
                ident = item.get('id')
                if self.parts and (ident is None or ident != self.item_id):
                    self.publish()
                if kind == 'item.completed' and isinstance(item.get('text'), str):
                    self.parts = [item['text']]
                    self.item_id = ident
                    if item.get('phase') == 'commentary':
                        self.publish()
            elif item.get('type') in ('command_execution', 'file_change', 'mcp_tool_call',
                                      'web_search', 'collab_tool_call', 'dynamic_tool_call'):
                self.publish()
            return
        step = ev.get('step_update')
        if isinstance(step, dict):
            if step.get('tool_name'):
                self.publish()
            elif step.get('step_type') == 'agent_response' and isinstance(step.get('text_delta'), str):
                self.parts.append(step['text_delta'])
        elif kind == 'content_block_start' and (ev.get('content_block') or {}).get('type') == 'tool_use':
            self.publish()
        elif isinstance(ev.get('delta'), dict) and isinstance(ev['delta'].get('text'), str):
            self.parts.append(ev['delta']['text'])
        elif kind == 'assistant' and isinstance(ev.get('message'), dict):
            blocks = ev['message'].get('content')
            if isinstance(blocks, list) and any(isinstance(b, dict) and b.get('type') == 'tool_use' for b in blocks):
                txt = ''.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))
                if txt and not self.parts:
                    self.parts = [txt]
                self.publish()
