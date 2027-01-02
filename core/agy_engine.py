"""AGY (Antigravity CLI) warm-pool / persistent session engine and Gemini direct HTTP engine."""
import atexit
import base64
import codecs
import hashlib
import json
import mimetypes
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

r = None

_agy_pool_lock = threading.Lock()
_agy_pool = {}
_agy_sessions = {}
_agy_counter_totals = {}
_agy_warming = set()
# Limit unused prewarmed workers separately from room sessions.
_AGY_POOL_TTL = 180
_AGY_POOL_MAX = 2
_AGY_SESSION_TTL = 600
_AGY_SESSION_MAX = 4
_AGY_SESSION_MAX_TURNS = 25


def init(relay):
    global r
    r = relay


def _agy_env():
    env = {'HOME': str(r.HOME), 'PATH': r.PATH_ENV, 'LANG': 'C.UTF-8', 'TZ': 'Asia/Seoul'}
    for k in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def _agy_unrestricted(room, route, mode_override=None):
    chat = room.split(':')[0] if ':' in str(room) else ''
    return (r.CONF.get('agy_skip_permissions') is True and chat in r.allowed_chats_set(include_owner=True)
            and r._native_access(room, route, mode_override=mode_override) == 'develop')


def _agy_exec_mode(room, route, mode_override=None):
    """Return AGY execution mode: 'full' (owner/develop), 'work' (sandboxed work), or 'plan'."""
    if _agy_unrestricted(room, route, mode_override=mode_override):
        return 'full'
    chat = room.split(':')[0] if ':' in str(room) else ''
    if (r.CONF.get('agy_skip_permissions') is True and chat in r.allowed_chats_set(include_owner=True)
            and r._native_access(room, route, mode_override=mode_override) == 'work'):
        return 'work'
    return 'plan'


def _kill_proc(proc):
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.wait(timeout=1.5)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except Exception:
            pass


def _kill_proc_bg(proc):
    threading.Thread(target=_kill_proc, args=(proc,), daemon=True).start()


def _agy_evict_room(room):
    with _agy_pool_lock:
        sess = _agy_sessions.pop(str(room), None)
    if sess and sess.get('proc') is not None:
        r._kill_proc_bg(sess['proc'])


def _agy_evict_all():
    with _agy_pool_lock:
        items = [v[0] for v in _agy_pool.values()]
        _agy_pool.clear()
        items.extend(v['proc'] for v in _agy_sessions.values() if v.get('proc') is not None)
        _agy_sessions.clear()
    for proc in items:
        r._kill_proc_bg(proc)


def _agy_cleanup_pool():
    with _agy_pool_lock:
        items = [v[0] for v in _agy_pool.values()]
        _agy_pool.clear()
        items.extend(v['proc'] for v in _agy_sessions.values() if v.get('proc') is not None)
        _agy_sessions.clear()
    for proc in items:
        _kill_proc(proc)


def _agy_reap_expired():
    now = r.time.monotonic()
    stale = []
    with _agy_pool_lock:
        for k in list(_agy_pool):
            proc, _, ts = _agy_pool[k]
            if proc.poll() is not None or now - ts >= _AGY_POOL_TTL:
                stale.append(_agy_pool.pop(k)[0])
        for rk in list(_agy_sessions):
            sess = _agy_sessions[rk]
            proc = sess.get('proc')
            if proc is None or proc.poll() is not None or now - sess.get('ts', 0) >= _AGY_SESSION_TTL:
                _agy_sessions.pop(rk, None)
                if proc is not None:
                    stale.append(proc)
    for proc in stale:
        _kill_proc_bg(proc)


atexit.register(_agy_cleanup_pool)


def _agy_stream_cmd(agy_bin, model, exec_mode, add_dirs, eff_arg, resume_sid=None):
    if exec_mode is True or exec_mode == 'full':
        cmd = [agy_bin, '--input-format', 'stream-json', '--output-format', 'stream-json',
               '--model', model, '--dangerously-skip-permissions', '--disable-slash-commands']
    elif exec_mode == 'work':
        cmd = [agy_bin, '--input-format', 'stream-json', '--output-format', 'stream-json',
               '--model', model, '--dangerously-skip-permissions', '--sandbox', '--disable-slash-commands']
    else:
        cmd = [agy_bin, '--input-format', 'stream-json', '--output-format', 'stream-json',
               '--model', model, '--mode', 'plan', '--sandbox', '--disable-slash-commands']
    for d in add_dirs:
        cmd[1:1] = ['--add-dir', d]
    if eff_arg:
        cmd[1:1] = ['--effort', eff_arg]
    if resume_sid and r.valid_sid(resume_sid):
        cmd[1:1] = ['--resume', resume_sid]
    return cmd


def _agy_spawn_stream(key, agy_bin, resume_sid=None, init_timeout=20.0):
    if r._draining.is_set():
        return None
    model, cwd_str, unrestricted, add_dirs, eff_arg = key
    proc = None
    sel = None
    try:
        cmd = _agy_stream_cmd(agy_bin, model, unrestricted, add_dirs, eff_arg, resume_sid=resume_sid)
        proc = r.subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=False, cwd=cwd_str, env=_agy_env(), start_new_session=True)
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ, 'out')
        sel.register(proc.stderr, selectors.EVENT_READ, 'err')
        buf = bytearray()
        init_line = None
        init_sid = None
        deadline = r.time.monotonic() + init_timeout
        j = r.control.current()
        while sel.get_map() and r.time.monotonic() < deadline and not r._draining.is_set() and not (j and j.stop.is_set()):
            for k, _ in sel.select(timeout=0.2):
                try:
                    chunk = os.read(k.fd, 65536)
                except OSError:
                    chunk = b''
                if not chunk:
                    sel.unregister(k.fileobj)
                    continue
                if k.data == 'out':
                    buf.extend(chunk)
                    while b'\n' in buf:
                        nl = buf.index(b'\n')
                        raw_ln = bytes(buf[:nl + 1])
                        del buf[:nl + 1]
                        try:
                            obj = json.loads(raw_ln.decode(errors='replace'))
                        except Exception:
                            continue
                        if isinstance(obj, dict) and obj.get('event') == 'init':
                            init_line = raw_ln.decode(errors='replace')
                            for sk in ('conversation_id', 'session_id'):
                                if r.valid_sid(obj.get(sk)):
                                    init_sid = obj[sk]
                                    break
                            break
                    if init_line is not None:
                        break
            if init_line is not None or r._draining.is_set():
                break
        if init_line is not None and proc.poll() is None:
            if r._draining.is_set():
                _kill_proc_bg(proc)
                proc = None
                return None
            ret = (proc, init_line, init_sid)
            proc = None
            return ret
    except Exception:
        pass
    finally:
        if sel is not None:
            try:
                sel.close()
            except Exception:
                pass
        if proc is not None:
            _kill_proc_bg(proc)
    return None


def _agy_prewarm(key, agy_bin):
    if r._draining.is_set():
        return
    now = r.time.monotonic()
    with _agy_pool_lock:
        if r._draining.is_set():
            return
        cur = _agy_pool.get(key)
        if cur and cur[0].poll() is None and now - cur[2] < _AGY_POOL_TTL - 30:
            return
        if key in _agy_warming:
            return
        _agy_warming.add(key)
    try:
        spawned = r._agy_spawn_stream(key, agy_bin)
        if spawned is not None:
            proc, init_line, _ = spawned
            evict = []
            with _agy_pool_lock:
                if r._draining.is_set():
                    evict.append(proc)
                else:
                    old = _agy_pool.pop(key, None)
                    if old:
                        evict.append(old[0])
                    _agy_pool[key] = (proc, init_line, r.time.monotonic())
                    while len(_agy_pool) > _AGY_POOL_MAX:
                        oldest_k = min(_agy_pool, key=lambda item: _agy_pool[item][2])
                        if oldest_k == key:
                            break
                        evict.append(_agy_pool.pop(oldest_k)[0])
            for old_p in evict:
                _kill_proc_bg(old_p)
    except Exception:
        pass
    finally:
        with _agy_pool_lock:
            _agy_warming.discard(key)


def _agy_prewarm_async(key, agy_bin):
    threading.Thread(target=r._agy_prewarm, args=(key, agy_bin), daemon=True).start()


def _agy_take_warm(key):
    now = r.time.monotonic()
    with _agy_pool_lock:
        cand = _agy_pool.pop(key, None)
        if cand:
            if cand[0].poll() is None and now - cand[2] < _AGY_POOL_TTL:
                return cand
            _kill_proc_bg(cand[0])
    return None


def _agy_take_session(room, key, sid=None):
    now = r.time.monotonic()
    with _agy_pool_lock:
        sess = _agy_sessions.pop(str(room), None)
    if not sess:
        return None
    proc = sess.get('proc')
    if (proc is not None and proc.poll() is None
            and now - sess.get('ts', 0) < _AGY_SESSION_TTL
            and sess.get('turns', 0) < _AGY_SESSION_MAX_TURNS
            and sess.get('key') == key
            and (not sid or sess.get('sid') == sid)):
        return sess
    if proc is not None:
        _kill_proc_bg(proc)
    return None


def _agy_put_session(room, sess):
    evict = []
    with _agy_pool_lock:
        old = _agy_sessions.pop(str(room), None)
        if old and old.get('proc') is not None and old['proc'] is not sess.get('proc'):
            evict.append(old['proc'])
        _agy_sessions[str(room)] = sess
        while len(_agy_sessions) > _AGY_SESSION_MAX:
            oldest_r = min(_agy_sessions, key=lambda r_k: _agy_sessions[r_k].get('ts', 0))
            if oldest_r == str(room):
                break
            popped = _agy_sessions.pop(oldest_r)
            if popped.get('proc') is not None:
                evict.append(popped['proc'])
    for p in evict:
        _kill_proc_bg(p)


def _agy_send_turn(proc, cmd, init_line, full, timeout, on_chunk=None, keep_alive=False):
    j = r.control.current()
    if j and j.stop.is_set():
        _kill_proc_bg(proc)
        raise r.control.Halt()
    payload = (json.dumps({'event': 'user', 'message': {'content': full}}, ensure_ascii=False) + '\n').encode()
    write_err = []
    def _write_turn():
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError as exc:
            write_err.append(exc)
    if len(payload) > 32768:
        writer_t = threading.Thread(target=_write_turn, daemon=True)
        writer_t.start()
    else:
        writer_t = None
        _write_turn()
        if write_err:
            _kill_proc_bg(proc)
            return None, False
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, 'out')
    sel.register(proc.stderr, selectors.EVENT_READ, 'err')
    out_buf = bytearray()
    err_buf = bytearray()
    pending_line = bytearray()
    dec = codecs.getincrementaldecoder('utf-8')('replace') if on_chunk is not None else None
    got_result = False
    got_error_event = False
    deadline = r.time.monotonic() + timeout
    try:
        while sel.get_map() and not (j and j.stop.is_set()) and r.time.monotonic() < deadline:
            if write_err:
                break
            for k, _ in sel.select(timeout=0.1):
                try:
                    chunk = os.read(k.fd, 65536)
                except OSError:
                    chunk = b''
                if not chunk:
                    sel.unregister(k.fileobj)
                    continue
                if k.data == 'out':
                    out_buf.extend(chunk)
                    if on_chunk is not None:
                        try:
                            piece = dec.decode(chunk)
                            if piece:
                                on_chunk(piece)
                        except Exception:
                            pass
                    pending_line.extend(chunk)
                    while b'\n' in pending_line:
                        nl = pending_line.index(b'\n')
                        raw_ln = bytes(pending_line[:nl])
                        del pending_line[:nl + 1]
                        if b'"result"' in raw_ln or b'"error"' in raw_ln:
                            try:
                                obj = json.loads(raw_ln.decode(errors='replace'))
                            except Exception:
                                continue
                            if isinstance(obj, dict) and obj.get('event') in ('result', 'error'):
                                got_result = True
                                if obj.get('event') == 'error':
                                    got_error_event = True
                                break
                    if got_result:
                        break
                else:
                    err_buf.extend(chunk)
            if got_result:
                break
        if writer_t is not None:
            writer_t.join(0.2)
        if write_err and not got_result:
            _kill_proc_bg(proc)
            return None, False
        if got_result:
            if dec is not None:
                try:
                    tail = dec.decode(b'', final=True)
                    if tail:
                        on_chunk(tail)
                except Exception:
                    pass
            sel.close()
            return subprocess.CompletedProcess(cmd, 0, init_line + out_buf.decode(errors='replace'), err_buf.decode(errors='replace')), (not got_error_event)
        if not sel.get_map() and not (j and j.stop.is_set()):
            if dec is not None:
                try:
                    tail = dec.decode(b'', final=True)
                    if tail:
                        on_chunk(tail)
                except Exception:
                    pass
            rem = max(0.05, min(2.0, deadline - r.time.monotonic()))
            rc = proc.wait(timeout=rem)
            if j and j.stop.is_set():
                raise r.control.Halt()
            return subprocess.CompletedProcess(cmd, rc, init_line + out_buf.decode(errors='replace'), err_buf.decode(errors='replace')), False
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
        if proc.returncode == -signal.SIGKILL and j and j.stop.is_set():
            raise r.control.Halt()
        raise r.control.Uncertain()
    except r.control.Halt:
        raise
    except Exception:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2)
            except Exception:
                pass
        raise r.control.Uncertain()
    finally:
        try:
            sel.close()
        except Exception:
            pass
        if not got_result or got_error_event or not keep_alive:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except Exception:
                        pass
            if writer_t is not None and writer_t.is_alive():
                writer_t.join(0.5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
        elif writer_t is not None and writer_t.is_alive():
            writer_t.join(0.5)


def _agy_run_warm(key, agy_bin, full, timeout, on_chunk=None):
    entry = r._agy_take_warm(key)
    if not entry:
        return None
    proc, init_line, _ = entry
    model, cwd_str, unrestricted, add_dirs, eff_arg = key
    cmd = _agy_stream_cmd(agy_bin, model, unrestricted, add_dirs, eff_arg)
    cp, _ = r._agy_send_turn(proc, cmd, init_line, full, timeout, on_chunk=on_chunk, keep_alive=False)
    return cp


def _delta_usage(cur, prev):
    if not isinstance(cur, dict):
        return None
    norm = dict(cur)
    if 'cache_read_tokens' in norm:
        norm.setdefault('cache_read_input_tokens', norm.pop('cache_read_tokens'))
    if isinstance(prev, dict):
        prev = dict(prev)
        if 'cache_read_tokens' in prev:
            prev.setdefault('cache_read_input_tokens', prev.pop('cache_read_tokens'))
        keys = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens',
                'cached_input_tokens', 'thinking_tokens', 'total_tokens')
        common = [k for k in keys if type(norm.get(k)) == int and type(prev.get(k)) == int]
        if common and all(0 <= prev[k] <= norm[k] for k in common):
            for k in common:
                norm[k] -= prev[k]
    cache = norm.get('cache_read_input_tokens')
    inp, output, total = norm.get('input_tokens'), norm.get('output_tokens'), norm.get('total_tokens')
    if (all(type(n) == int for n in (cache, inp, output, total)) and 0 < cache <= inp
            and not norm.get('cache_creation_input_tokens') and total == inp + output):
        norm['cached_input_tokens'] = norm.pop('cache_read_input_tokens')
    return norm


def _agy_turn_usage(room, model, sid, res_sid, usage, previous, steps):
    key = (room, model, res_sid or sid)
    if r.valid_sid(key[-1]):
        with _agy_pool_lock:
            saved = _agy_counter_totals.pop(key, None)
            _agy_counter_totals[key] = {k: v for k, v in usage.items() if type(v) == int and k.endswith('_tokens')}
            if len(_agy_counter_totals) > 128:
                _agy_counter_totals.pop(next(iter(_agy_counter_totals)))
        if sid and res_sid and sid != res_sid:
            previous = None
        if previous is None and sid == key[-1] and saved and steps:
            counts = [r._usage_counts(_delta_usage(step, None)) for step in steps]
            if all(counts):
                actual = tuple(map(sum, zip(*counts)))
                if actual == r._usage_counts(_delta_usage(usage, saved)) and actual[0] > 0:
                    previous = saved
    return _delta_usage(usage, previous)


def _fit_prompt_with_note(note, body, max_bytes):
    full = f'{note}{body}' if note else body
    if len(full.encode('utf-8')) <= max_bytes:
        return full
    note_b = len((note or '').encode('utf-8'))
    rem_bytes = max(0, max_bytes - note_b)
    fitted = r._fit_context(body, rem_bytes) if rem_bytes > 0 else ''
    while fitted and len(fitted.encode('utf-8')) > rem_bytes:
        cut = max(1, len(fitted) // 4)
        fitted = r._fit_context(fitted, max(0, len(fitted) - cut)) if len(fitted) > cut else ''
    return f'{note}{fitted}' if note else fitted


def run_agy(room, prompt, route, note, on_chunk=None):
    raw_model = str(route.get('model') or 'gemini-4-neon-high')
    if not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}', raw_model):
        raise ValueError('invalid agy model')
    model, eff_arg = r._resolve_agy(raw_model, route, room)
    if not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}', model):
        raise ValueError('invalid agy model')
    cwd = r.work_dir(room, route)
    ephemeral = bool(route.get('ephemeral')) or '_lane' not in route
    sid = route.get('_resume') if not ephemeral else None
    agy_bin = shutil.which('agy', path=r.PATH_ENV) or 'agy'
    imgs = [Path(p) for p in route.get('_images', ())[:4] if Path(p).is_file() and Path(p).resolve().is_relative_to(r.workspace(room))]
    img_hint = ''
    if imgs:
        img_list = '\n'.join(f'- {p}' for p in imgs)
        img_hint = f'\n\n[첨부 이미지 확인 필수]\n아래 첨부 이미지 파일을 반드시 read_file 도구로 직접 열어서 내용을 확인한 뒤 답변해:\n{img_list}'
    nh_agy = route.get('_base_note_hash')
    if sid:
        if nh_agy and r.kv_get('notehash:' + r.scope(room)) != nh_agy:
            note_part = f'[시스템 안내 갱신]\n{note}\n\n'
            r.kv_set('notehash:' + r.scope(room), nh_agy)
        elif route.get('_dyn_note_delta'):
            note_part = f"{route['_dyn_note_delta']}\n\n"
        else:
            note_part = ''
    else:
        if nh_agy:
            r.kv_set('notehash:' + r.scope(room), nh_agy)
        note_part = f'{note}\n\n'
    full = _fit_prompt_with_note(note_part, prompt, max(1000, 110000 - len(img_hint.encode('utf-8')))) + img_hint
    exec_mode = _agy_exec_mode(room, route)
    if exec_mode == 'full':
        cmd = [agy_bin, '--output-format', 'stream-json', '--model', model, '--dangerously-skip-permissions', '--disable-slash-commands']
    elif exec_mode == 'work':
        cmd = [agy_bin, '--output-format', 'stream-json', '--model', model, '--dangerously-skip-permissions', '--sandbox', '--disable-slash-commands']
    else:
        cmd = [agy_bin, '--output-format', 'stream-json', '--model', model, '--mode', 'plan', '--sandbox', '--disable-slash-commands']
    add_dirs = []
    if imgs:
        ws = r.workspace(room)
        if not ws.resolve().is_relative_to(cwd.resolve()):
            add_dirs.append(str(ws))
            cmd[1:1] = ['--add-dir', str(ws)]
    if eff_arg:
        cmd[1:1] = ['--effort', eff_arg]
    if sid and r.valid_sid(sid):
        cmd[1:1] = ['--resume', sid]
    cmd.append(f'--print={full}')
    cb = on_chunk if on_chunk is not None else getattr(r.meter, 'on_chunk', None)
    env = _agy_env()
    note_hash = route.get('_base_note_hash') or hashlib.sha256(note.encode()).hexdigest()[:16]
    warm_enabled = (r.control.managed and r.CONF.get('agy_warm_pool') is True and r.control.run is r._ORIG_CONTROL_RUN)
    allow_persist = (warm_enabled and not ephemeral and r.is_owner_route(route)
                     and not route.get('_delegate_depth') and not route.get('_fast_chat'))
    warm_key = (model, str(cwd), exec_mode == 'full', tuple(add_dirs), eff_arg) if warm_enabled else None
    p = None
    live_proc = None
    live_turns = 0
    prev_usage = None
    consumed_cold_pool = False
    r.meter.turn_base_usage = None
    try:
        if allow_persist:
            sess = r._agy_take_session(room, warm_key, sid)
            if sess is not None:
                s_proc = sess['proc']
                delta_base = route.get('_delta_prompt') if route.get('_delta_prompt') else prompt
                if sess.get('note_hash') != note_hash:
                    turn_note_part = f'[시스템 안내 갱신]\n{note}\n\n'
                elif route.get('_dyn_note_delta'):
                    turn_note_part = f"{route['_dyn_note_delta']}\n\n"
                else:
                    turn_note_part = ''
                turn_full = _fit_prompt_with_note(turn_note_part, delta_base, max(1000, 110000 - len(img_hint.encode('utf-8')))) + img_hint
                s_cmd = _agy_stream_cmd(agy_bin, model, exec_mode, add_dirs, eff_arg, resume_sid=sid)
                r.meter.turn_base_usage = sess.get('usage')
                p, got_ok = r._agy_send_turn(s_proc, s_cmd, '', turn_full, r.RUN_TIMEOUT, on_chunk=cb, keep_alive=True)
                if p is not None:
                    prev_usage = sess.get('usage')
                if p is not None and got_ok and s_proc.poll() is None:
                    live_proc = s_proc
                    live_turns = sess.get('turns', 0) + 1
                else:
                    r.meter.turn_base_usage = None
                    if p is not None and got_ok:
                        _kill_proc_bg(s_proc)
            if p is None:
                if not sid:
                    entry = r._agy_take_warm(warm_key)
                    if entry is not None:
                        consumed_cold_pool = True
                        s_proc, init_line, _ = entry
                    else:
                        spawned = r._agy_spawn_stream(warm_key, agy_bin)
                        s_proc, init_line, _ = spawned if spawned is not None else (None, '', None)
                else:
                    spawned = r._agy_spawn_stream(warm_key, agy_bin, resume_sid=sid)
                    s_proc, init_line, _ = spawned if spawned is not None else (None, '', None)
                if s_proc is not None:
                    s_cmd = _agy_stream_cmd(agy_bin, model, exec_mode, add_dirs, eff_arg, resume_sid=sid)
                    p, got_ok = r._agy_send_turn(s_proc, s_cmd, init_line, full, r.RUN_TIMEOUT, on_chunk=cb, keep_alive=True)
                    if p is not None and got_ok and s_proc.poll() is None:
                        live_proc = s_proc
                        live_turns = 1
                    elif p is not None and got_ok:
                        _kill_proc_bg(s_proc)
        elif warm_enabled and not sid and not route.get('_bg_subagent'):
            p = r._agy_run_warm(warm_key, agy_bin, full, r.RUN_TIMEOUT, cb)
            if p is not None and not route.get('_fast_chat'):
                consumed_cold_pool = True
        if p is None:
            run_to = float(route.get('_timeout_s') or r.RUN_TIMEOUT)
            run_kw = dict(input='', capture_output=True, text=True, timeout=run_to, cwd=str(cwd), env=env)
            if cb is not None:
                run_kw['on_chunk'] = cb
            p = r.control.run(cmd, **run_kw)
    finally:
        if consumed_cold_pool and warm_key is not None and not r._draining.is_set() and not (r.control.current() and r.control.current().stop.is_set()):
            r._agy_prewarm_async(warm_key, agy_bin)
    try:
        raw_out = r._txt(getattr(p, 'stdout', '')).strip()
        raw_err = r._txt(getattr(p, 'stderr', '')).strip()
        combined = raw_err + '\n' + raw_out
        if p.returncode:
            if r.EXPIRED_PAT.search(combined):
                raise r.AuthError('OAuth session expired')
            if r.RATE_PAT.search(combined):
                raise r.RateLimitError(combined[-200:])
            if r.AUTH_PAT.search(combined):
                raise r.AuthError(combined[-200:])
            raise RuntimeError(f'agy 실패 (exit {p.returncode}): {combined[-300:]}')
        res_text = ''
        parts_buf = []
        last_parts_buf = []
        last_resp_idx = None
        res_sid = None
        final_usage = None
        step_usage = None
        denied = []
        response_steps = []
        for ln in raw_out.splitlines():
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            for sk in ('session_id', 'conversation_id'):
                if obj.get(sk) and r.valid_sid(obj.get(sk)):
                    res_sid = obj[sk]
            res = obj.get('result')
            su = obj.get('step_update')
            if isinstance(res, dict):
                if res.get('conversation_id') and r.valid_sid(res.get('conversation_id')):
                    res_sid = res['conversation_id']
                if isinstance(res.get('usage'), dict):
                    final_usage = res['usage']
                if isinstance(res.get('denied_actions'), list):
                    for da in res['denied_actions']:
                        if isinstance(da, dict):
                            denied.append(str(da.get('display_name') or da.get('action') or 'tool'))
                st = str(res.get('status') or '')
                if st and st.upper() != 'SUCCESS':
                    msg = str(res.get('error') or res.get('response') or st)
                    if r.AUTH_PAT.search(msg):
                        raise r.AuthError(msg[:200])
                    if r.RATE_PAT.search(msg):
                        raise r.RateLimitError(msg[:200])
                    raise RuntimeError(msg[:200])
                if isinstance(res.get('response'), str) and res['response'].strip():
                    res_text = res['response'].strip()
            elif isinstance(su, dict):
                if su.get('conversation_id') and r.valid_sid(su.get('conversation_id')):
                    res_sid = su['conversation_id']
                if isinstance(su.get('usage'), dict):
                    step_usage = su['usage']
                if su.get('tool_name'):
                    if parts_buf:
                        last_parts_buf = list(parts_buf)
                        parts_buf.clear()
                if su.get('step_type') == 'agent_response':
                    sidx = su.get('step_index')
                    if sidx is not None and sidx != last_resp_idx:
                        if parts_buf:
                            last_parts_buf = list(parts_buf)
                            parts_buf.clear()
                        last_resp_idx = sidx
                    if su.get('state') == 'DONE':
                        response_steps.append(su.get('usage'))
                    if isinstance(su.get('text_delta'), str):
                        parts_buf.append(su['text_delta'])
            if isinstance(obj.get('usage'), dict):
                final_usage = obj['usage']
            elif isinstance(obj.get('message'), dict) and isinstance(obj['message'].get('usage'), dict):
                final_usage = obj['message']['usage']
            if obj.get('is_error') or obj.get('type') == 'error' or obj.get('event') == 'error':
                msg = str(obj.get('result') or obj.get('error') or '')
                if r.AUTH_PAT.search(msg):
                    raise r.AuthError(msg[:200])
                if r.RATE_PAT.search(msg):
                    raise r.RateLimitError(msg[:200])
                raise RuntimeError(msg[:200] or 'agy error')
            if isinstance(res, str) and res.strip():
                res_text = res.strip()
            elif isinstance(obj.get('message'), dict):
                for blk in obj['message'].get('content') or ():
                    if isinstance(blk, dict) and blk.get('type') == 'text' and isinstance(blk.get('text'), str):
                        parts_buf.append(blk['text'])
            elif isinstance(obj.get('delta'), dict) and isinstance(obj['delta'].get('text'), str):
                parts_buf.append(obj['delta']['text'])
        chosen_u = final_usage or step_usage
        if isinstance(chosen_u, dict):
            norm_u = _agy_turn_usage(room, model, sid, res_sid, chosen_u, prev_usage, response_steps) if not ephemeral else _delta_usage(chosen_u, None)
            size = r._context_size(chosen_u.get('last_token_usage'))
            if not size and len(response_steps) == 1 and isinstance(response_steps[0], dict):
                step_size = r._context_size(_delta_usage(response_steps[0], None))
                if step_size == r._context_size(norm_u):
                    size = step_size
            r.measure('agy', model, norm_u, context_size=size)
        if route.get('_bg_subagent') and parts_buf:
            res_text = ''.join(parts_buf).strip()
        if not res_text and (parts_buf or last_parts_buf):
            res_text = ''.join(parts_buf or last_parts_buf).strip()
        if not res_text and raw_out and not raw_out.startswith('{'):
            res_text = raw_out
        if not res_text and (denied or 'auto-denied' in raw_err):
            acts = ', '.join(dict.fromkeys(denied)) or '권한 필요 도구'
            res_text = f'⚠️ Gemini(agy) 백그라운드 모드에서 승인이 필요한 동작({acts})이 자동 차단되어 중단됐어. 명령·파일 실행은 /model로 GPT를 쓰거나 대화·recall 검색으로 다시 요청해 줘.'
        if not res_text:
            raise r.EmptyResponseError('agy empty response')
        if not ephemeral and (res_sid or sid):
            route['_result'] = res_sid or sid
        if (live_proc is not None and allow_persist and live_proc.poll() is None
                and live_turns < _AGY_SESSION_MAX_TURNS and not r._draining.is_set()
                and not (r.control.current() and r.control.current().stop.is_set())):
            norm_store = dict(chosen_u) if isinstance(chosen_u, dict) else prev_usage
            if isinstance(norm_store, dict) and 'cache_read_input_tokens' not in norm_store and 'cache_read_tokens' in norm_store:
                norm_store['cache_read_input_tokens'] = norm_store['cache_read_tokens']
            r._agy_put_session(room, {
                'proc': live_proc, 'sid': res_sid or sid, 'key': warm_key,
                'note_hash': note_hash, 'ts': r.time.monotonic(), 'turns': live_turns, 'usage': norm_store,
            })
            live_proc = None
        # Strip CLI-only '다음에 하실 일' footer if an agy session leaks it into Telegram.
        stripped = re.sub(
            r'(?:\n+[ \t]*---+[ \t]*)?\n+[ \t]*(?:#{1,4}[ \t]*)?(?:\*\*)?다음에 하실 일(?:\*\*)?[ \t]*\n[\s\S]{0,400}\Z',
            '',
            res_text,
        ).strip()
        if stripped:
            res_text = stripped
        return res_text
    finally:
        r.meter.turn_base_usage = None
        if live_proc is not None:
            _kill_proc_bg(live_proc)


def run_gemini(room, prompt, route, note):
    model = str(route.get('model') or 'gemini-2.5-flash')
    if not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}', model):
        raise ValueError('invalid gemini model')
    api_key = os.environ.get('GEMINI_API_KEY')
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY 없음')
    parts = [{'text': prompt}]
    for p in route.get('_images', ())[:4]:
        img = Path(p)
        if img.is_file() and img.resolve().is_relative_to(r.workspace(room)) and img.stat().st_size <= 3500000:
            mime = mimetypes.guess_type(img.name)[0] or 'image/png'
            parts.append({'inlineData': {'mimeType': mime, 'data': base64.b64encode(img.read_bytes()).decode()}})
    body = json.dumps({'systemInstruction': {'parts': [{'text': note}]}, 'contents': [{'role': 'user', 'parts': parts}]}).encode()
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json', 'x-goog-api-key': api_key})
    j = r.control.current()
    if j and j.stop.is_set():
        raise r.control.Halt()
    box = {}
    def fetch():
        try:
            with r.urllib.request.urlopen(req, timeout=min(r.RUN_TIMEOUT, 180)) as resp:
                box['data'] = json.loads(resp.read(2000000))
        except Exception as e:
            box['err'] = e
    th = threading.Thread(target=fetch, daemon=True)
    th.start()
    while th.is_alive():
        if j and j.stop.is_set():
            raise r.control.Halt()
        th.join(0.1)
    if j and j.stop.is_set():
        raise r.control.Halt()
    if 'err' in box:
        e = box['err']
        if isinstance(e, urllib.error.HTTPError):
            err_body = e.read(4096).decode(errors='replace')
            if e.code in (401, 403):
                raise r.AuthError(err_body[:200]) from None
            if e.code == 429 or r.RATE_PAT.search(err_body):
                raise r.RateLimitError(err_body[:200]) from None
            raise RuntimeError(f'gemini 실패 ({e.code})') from None
        raise e
    data = box.get('data') or {}
    u = data.get('usageMetadata') if isinstance(data.get('usageMetadata'), dict) else {}
    if u:
        usage = {'input_tokens': int(u.get('promptTokenCount', 0) or 0),
                 'output_tokens': int(u.get('candidatesTokenCount', 0) or 0)}
        cached = u.get('cachedContentTokenCount')
        if type(cached) == int and 0 <= cached <= usage['input_tokens']:
            usage['cached_input_tokens'] = cached
        r.measure('gemini', model, usage)
    cands = data.get('candidates') or []
    txt = ''.join(p.get('text', '') for p in ((cands[0].get('content') or {}).get('parts') or []) if isinstance(p, dict)) if cands else ''
    if not txt.strip():
        raise r.EmptyResponseError('gemini empty response')
    return txt.strip()
