"""Telegram Bot API client (keep-alive HTTPS pool), media/voice helpers, flood control, and progress cards."""
import collections
import http.client
import json
import mimetypes
import re
import select
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

r = None
_ORIG_HTTPS_CONN = http.client.HTTPSConnection
_chat_flood_until = {}
_chat_writes_lock = threading.Lock()
_chat_writes = {}
_active_streams_lock = threading.Lock()
_active_streams = {}

_SAFE_BINARY_MEDIA_EXTS = frozenset({
    '.png', '.jpg', '.jpeg', '.webp', '.gif',
    '.mp3', '.ogg', '.oga', '.wav', '.aac', '.flac', '.m4a', '.opus', '.webm',
    '.mp4',
})


def init(relay):
    global r
    r = relay


class TG:
    def __init__(self, token):
        self.base = f'https://api.telegram.org/bot{token}/'
        self.fbase = f'https://api.telegram.org/file/bot{token}/'
        self._parsed = urllib.parse.urlsplit(self.base)
        self._pool = []
        self._pool_lock = threading.Lock()
        self._ssl_ctx = ssl.create_default_context() if self._parsed.scheme == 'https' else None

    def _conn_alive(self, conn):
        sock = getattr(conn, 'sock', None)
        if sock is None:
            return not isinstance(conn, _ORIG_HTTPS_CONN)
        try:
            fd = sock.fileno()
        except Exception:
            return not isinstance(conn, _ORIG_HTTPS_CONN)
        if not isinstance(fd, int) or fd < 0:
            return not isinstance(conn, _ORIG_HTTPS_CONN)
        try:
            rlist, _, _ = select.select([fd], [], [], 0)
            return not rlist
        except Exception:
            return False

    def _new_conn(self, timeout):
        conn_cls = r.http.client.HTTPSConnection
        try:
            return conn_cls(
                self._parsed.hostname, self._parsed.port or 443, timeout=timeout, context=self._ssl_ctx
            )
        except TypeError:
            return conn_cls(self._parsed.hostname, self._parsed.port or 443, timeout=timeout)

    def _acquire(self, timeout):
        now = r.time.monotonic()
        stale = []
        conn = None
        with self._pool_lock:
            while self._pool:
                c, ts = self._pool.pop()
                if now - ts < 45.0:
                    conn = c
                    break
                stale.append(c)
        for c in stale:
            try:
                c.close()
            except Exception:
                pass
        if conn is not None:
            if not self._conn_alive(conn):
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            else:
                conn.timeout = timeout
                try:
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                except OSError:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
        if conn is not None:
            return conn, True
        return self._new_conn(timeout), False

    def _release(self, conn):
        with self._pool_lock:
            if len(self._pool) < 12:
                self._pool.append((conn, r.time.monotonic()))
                return
        try:
            conn.close()
        except Exception:
            pass

    def call(self, method, _to=70, **params):
        if method not in ('getFile', 'sendChatAction'):
            r.effect()
        if method in ('sendMessage', 'editMessageText') and params.get('chat_id') is not None:
            _note_chat_write(params['chat_id'])
        data = urllib.parse.urlencode({
            k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
            for k, v in params.items() if v is not None
        }).encode()
        if self._parsed.scheme == 'https':
            headers = {'Content-Type': 'application/x-www-form-urlencoded', 'Connection': 'keep-alive'}
            path = self._parsed.path + method
            idempotent = method != 'sendMessage'
            for attempt in range(2):
                conn, reused = self._acquire(_to)
                try:
                    conn.request('POST', path, body=data, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    if resp.will_close or resp.status >= 500:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    else:
                        self._release(conn)
                    return json.loads(raw or b'{}')
                except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError, TimeoutError) as exc:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if attempt == 0 and reused and (idempotent or isinstance(exc, BrokenPipeError)):
                        continue
                    raise
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
        req = urllib.request.Request(self.base + method, data=data)
        try:
            with r.urllib.request.urlopen(req, timeout=_to) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read() or b'{}')

    def album(self, chat, topic, files):
        media = [dict(type='photo', media=f'attach://pic{i}') for i in range(len(files))]
        return self.upload('sendMediaGroup', None, None, _files=files, chat_id=chat,
                           message_thread_id=topic, media=json.dumps(media))

    def upload(self, method, field, path, *, _data=None, _files=None, _thumbnail=None, **params):
        b = uuid.uuid4().hex
        body = b''
        for k, v in params.items():
            if v is None:
                continue
            body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        files = [(f'pic{i}', p, data) for i, (p, data) in enumerate(_files)] if _files else [
            (field, path, _data)
        ]
        if _thumbnail is not None:
            files.append(('thumbnail', 'thumbnail.jpg', _thumbnail))
        for key, p, data in files:
            fn = re.sub(r'[\r\n"\\]', '_', Path(p).name)
            ctype = mimetypes.guess_type(fn)[0] or 'application/octet-stream'
            body += (
                f'--{b}\r\nContent-Disposition: form-data; name="{key}"; filename="{fn}"\r\n'
                f'Content-Type: {ctype}\r\n\r\n'
            ).encode() + (data if data is not None else Path(p).read_bytes()) + b'\r\n'
        body += f'--{b}--\r\n'.encode()
        req = urllib.request.Request(
            self.base + method, data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={b}'},
        )
        def send():
            try:
                with r.urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 429):
                    raise
                return json.loads(exc.read())
        return r._flood_call(send, params.get('chat_id'))

    def download(self, file_id, dest_dir):
        if Path(dest_dir) != r.INBOX or r.INBOX.resolve() != r.INBOX:
            raise PermissionError()
        info = None
        for attempt in range(3):
            try:
                info = self.call('getFile', _to=20, file_id=file_id)
                break
            except Exception:
                if attempt >= 2 or (r.control.current() and r.control.current().stop.is_set()):
                    raise
                r.time.sleep(0.5 * (attempt + 1))
        if not isinstance(info, dict) or info.get('ok') is not True or not (info.get('result') or {}).get('file_path'):
            desc = (info or {}).get('description') if isinstance(info, dict) else 'invalid response'
            raise RuntimeError(f'getFile failed: {desc}')
        fp = info['result']['file_path']
        qfp = urllib.parse.quote(fp, safe='/')
        dest = r.INBOX / f"{uuid.uuid4().hex}_{Path(fp).name}"
        for attempt in range(3):
            try:
                with dest.open('xb') as stream:
                    with r.urllib.request.urlopen(self.fbase + qfp, timeout=45) as response:
                        while chunk := response.read(65536):
                            if stream.tell() + len(chunk) > 20 * 1024 * 1024:
                                raise ValueError('attachment too large')
                            if r.control.current() and r.control.current().stop.is_set():
                                raise r.control.Halt()
                            stream.write(chunk)
                return dest
            except (ValueError, r.control.Halt):
                dest.unlink(missing_ok=True)
                raise
            except Exception:
                dest.unlink(missing_ok=True)
                if attempt >= 2 or (r.control.current() and r.control.current().stop.is_set()):
                    raise
                r.time.sleep(0.5 * (attempt + 1))
        raise RuntimeError('download failed')


def transcribe(path):
    code = """import sys, faster_whisper
m=faster_whisper.WhisperModel('base',device='cpu',compute_type='int8',local_files_only=True)
print(' '.join(seg.text for seg in m.transcribe(sys.argv[1],language='ko')[0]))"""
    result = r.control.run(
        [r.PY, '-I', '-B', '-c', code, str(path)], input='', capture_output=True, text=True, timeout=300,
        env={'PATH': r.PATH_ENV, 'HF_HOME': str(r.BASE / 'models'), 'HF_HUB_OFFLINE': '1'},
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError('silent')
    return result.stdout.strip()


def send_voice(tg, chat, tid, reply, path=None, text=None):
    with tempfile.TemporaryDirectory(dir=r.DATA) as d:
        if path is None:
            if r.CONF.get('allow_external') is not True or r.CONF.get('tts_backend', 'local') != 'edge':
                path = Path(d) / 'speech.wav'
                r.subprocess.run(
                    [r.PY, '-I', '-B', str(r.BASE / 'core/local_voice.py'), str(path)], input=text[:1200],
                    env={'PATH': r.PATH_ENV}, text=True, capture_output=True, timeout=60, check=True,
                )
        if path is None:
            path = Path(d) / 'speech.mp3'
            r.subprocess.run(
                [r.PY, '-I', '-B', '-m', 'edge_tts', '--voice', 'ko-KR-SunHiNeural', '--file', '/dev/stdin',
                 '--write-media', str(path)], input=text[:1200], env={'PATH': r.PATH_ENV},
                text=True, capture_output=True, timeout=60, check=True,
            )
        ffmpeg = r.tool('FFMPEG', 'ffmpeg')
        dest = Path(d) / 'reply.ogg'
        r.subprocess.run(
            [ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-i', str(path),
             '-vn', '-ac', '1', '-c:a', 'libopus', str(dest)],
            env={'PATH': r.PATH_ENV}, capture_output=True, timeout=90, check=True,
        )
        if r.control.current() and r.control.current().stop.is_set():
            raise r.control.Uncertain()
        if not tg.upload('sendVoice', 'voice', dest, chat_id=chat, message_thread_id=tid, reply_to_message_id=reply).get('ok'):
            raise RuntimeError('sendVoice failed')


def _safe_err(exc):
    name = type(exc).__name__
    msg = ' '.join(str(exc).split())
    if not msg or r.SECRET.search(msg):
        return name
    return f'{name}: {msg[:120]}'


def _note_chat_write(chat):
    now = r.time.monotonic()
    cutoff = now - 60.0
    with _chat_writes_lock:
        dq = _chat_writes.get(chat)
        if dq is None:
            dq = collections.deque()
            _chat_writes[chat] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(now)


def _chat_write_count(chat, window_s=60.0):
    now = r.time.monotonic()
    cutoff = now - window_s
    with _chat_writes_lock:
        dq = _chat_writes.get(chat)
        if not dq:
            return 0
        while dq and dq[0] < cutoff:
            dq.popleft()
        return len(dq)


def _stream_enter(chat):
    with _active_streams_lock:
        _active_streams[chat] = _active_streams.get(chat, 0) + 1


def _stream_leave(chat):
    with _active_streams_lock:
        cur = _active_streams.get(chat, 0) - 1
        if cur <= 0:
            _active_streams.pop(chat, None)
        else:
            _active_streams[chat] = cur


def _draft_interval(chat, base_s):
    """Adaptive streaming interval aware of Telegram's per-chat write limits and concurrent rooms."""
    n = _chat_write_count(chat, 60.0)
    with _active_streams_lock:
        active = max(1, _active_streams.get(chat, 1))
    if chat < 0:
        # Supergroups share ~20 send/edit calls per 60s across all topics.
        # Reserve the last ~4 slots so finalize() never hits 429, and scale pace when multiple topics stream together.
        scaled = base_s * min(active, 4) if active > 1 else base_s
        if n >= 16:
            return None
        if n >= 14:
            return max(scaled, 2.2)
        if n >= 10:
            return max(scaled, 1.35)
        if n >= 6:
            return max(scaled, 0.85)
        return scaled
    if n >= 24:
        return max(base_s, 1.2)
    if n >= 16:
        return max(base_s, 0.65)
    return base_s


def _is_flooded(chat):
    return r.time.monotonic() < _chat_flood_until.get(chat, 0.0)


def _flood_remaining(chat):
    return max(0.0, _chat_flood_until.get(chat, 0.0) - r.time.monotonic())


def _note_flood(chat, resp):
    if isinstance(resp, dict) and resp.get('error_code') == 429:
        ra = 5
        try:
            ra = int((resp.get('parameters') or {}).get('retry_after') or 0)
        except (TypeError, ValueError):
            ra = 0
        if ra <= 0:
            m = re.search(r'retry after\s+(\d+)', str(resp.get('description') or ''), re.I)
            ra = int(m.group(1)) if m else 5
        until = r.time.monotonic() + min(max(ra, 1), 120) + 0.5
        if until > _chat_flood_until.get(chat, 0.0):
            _chat_flood_until[chat] = until
        r.log.warning('telegram 429 chat=%s retry_after=%s', chat, ra)
        return True
    return False


def _flood_call(send, chat=None):
    for attempt in range(3):
        result = send()
        if result.get('error_code') != 429:
            break
        if chat is not None:
            _note_flood(chat, result)
        delay = float((result.get('parameters') or {}).get('retry_after', 1))
        if delay > 5 or attempt == 2 or (r.control.current() and r.control.current().stop.is_set()):
            break
        r.time.sleep(max(0, delay))
    return result


def _send_chunk(tg, chat_id, thread_id, reply_to, c):
    res = r._flood_call(
        lambda: tg.call('sendMessage', chat_id=chat_id, message_thread_id=thread_id,
                        text=r.md_to_html(c), parse_mode='HTML',
                        reply_to_message_id=reply_to, link_preview_options={'is_disabled': True}),
        chat_id,
    )
    if res.get('ok') is False and res.get('error_code') == 400 and reply_to is not None and 'replied' in str(res.get('description') or '').lower():
        reply_to = None
        res = tg.call('sendMessage', chat_id=chat_id, message_thread_id=thread_id,
                      text=r.md_to_html(c), parse_mode='HTML',
                      reply_to_message_id=None, link_preview_options={'is_disabled': True})
    if res.get('ok') is False and res.get('error_code') in (400, None):
        res = tg.call('sendMessage', chat_id=chat_id, message_thread_id=thread_id, text=c,
                      reply_to_message_id=reply_to, link_preview_options={'is_disabled': True})
        if res.get('ok') is False and res.get('error_code') == 429:
            _note_flood(chat_id, res)
    return res


def _validate_artifact_safe(path):
    p = Path(path)
    if p.suffix.lower() in _SAFE_BINARY_MEDIA_EXTS:
        return
    if r.SECRET.search(p.name) or p.stat().st_size > 50_000_000:
        raise PermissionError('unsafe attachment')
    raw = p.read_bytes()
    if len(raw) <= 10_000_000 and b'\0' not in raw[:8192]:
        try:
            raw.decode('utf-8')
            return r.relay_media.mask_text(raw, p.suffix.lower(), r.SECRET)
        except UnicodeDecodeError:
            return raw
    return raw


def _video_meta(path):
    """Read the dimensions and duration for sendVideo."""
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                              '-show_entries', 'stream=width,height:format=duration',
                              '-of', 'json', str(path)], capture_output=True, text=True, timeout=15).stdout
        d = json.loads(out or '{}')
        st = (d.get('streams') or [{}])[0]
        meta = {'supports_streaming': 'true'}
        if st.get('width') and st.get('height'):
            meta['width'], meta['height'] = int(st['width']), int(st['height'])
        dur = (d.get('format') or {}).get('duration')
        if dur:
            meta['duration'] = int(round(float(dur)))
        return meta
    except Exception:
        return {}


def _video_upload_options(path):
    options = _video_meta(path)
    try:
        thumbnail = subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-map', '0:v:0',
            '-frames:v', '1', '-vf',
            "scale='max(1,trunc(320*min(dar,1)))':'max(1,trunc(320/max(dar,1)))',setsar=1",
            '-c:v', 'mjpeg', '-q:v', '5', '-f', 'image2pipe', 'pipe:1',
        ], capture_output=True, check=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return options
    if 0 < len(thumbnail) < 200_000:
        options['_thumbnail'] = thumbnail
    return options


def _upload_video(tg, path, **params):
    data = params.get('_data')
    if data is None:
        options = _video_upload_options(path)
    else:
        # The delivery queue retains the original filename and bytes, but no source path.
        with tempfile.NamedTemporaryFile(suffix='.mp4') as video:
            video.write(data)
            video.flush()
            options = _video_upload_options(video.name)
    return tg.upload('sendVideo', 'video', path, **params, **options)


def _upload_artifact(tg, path, chat_id, thread_id, data=None):
    params = dict(chat_id=chat_id, message_thread_id=thread_id)
    if data is not None:
        params['_data'] = data
    if path.suffix.lower() in ('.mp3', '.ogg', '.m4a', '.wav'):
        method, field = {'.mp3': ('sendAudio', 'audio'), '.m4a': ('sendAudio', 'audio'), '.ogg': ('sendVoice', 'voice')}.get(path.suffix.lower(), ('sendDocument', 'document'))
        return tg.upload(method, field, path, **params)
    if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp', '.mp4'):
        is_video = path.suffix.lower() == '.mp4'
        size_b = len(data) if data is not None else (path.stat().st_size if path.is_file() else 0)
        # Telegram sendPhoto rejects images over 10MB; send oversized images directly as documents.
        if is_video or size_b <= 9_500_000:
            try:
                if is_video:
                    result = _upload_video(tg, path, **params)
                else:
                    result = tg.upload('sendPhoto', 'photo', path, **params)
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 413):
                    raise
            else:
                if result.get('ok') or result.get('error_code') == 429:
                    return result
                if result.get('error_code') not in (400, 413):
                    raise RuntimeError('artifact upload failed')
    return tg.upload('sendDocument', 'document', path, **params)


def send_reply(tg, chat_id, thread_id, reply_to, text):
    as_voice = '[[audio_as_voice]]' in text
    text = text.replace('[[audio_as_voice]]', '').strip()
    media = re.findall(r'(?m)^\s*MEDIA:(\S+)\s*$', text)
    text = re.sub(r'(?m)^\s*MEDIA:\S+\s*$', '', text).strip()
    first = True
    for c in r.chunks(text) if text else []:
        if r.control.current() and r.control.current().stop.is_set():
            raise r.control.Uncertain()
        res = r._send_chunk(tg, chat_id, thread_id, reply_to if first else None, c)
        if res.get('ok') is not True:
            raise RuntimeError('text delivery failed')
        first = False
    for m in media:
        p = Path(m)
        if not p.is_file() or not p.resolve().is_relative_to(r.workspace(f'{chat_id}:{thread_id or 0}')):
            tg.call('sendMessage', chat_id=chat_id, message_thread_id=thread_id, text=f'(첨부 실패: 파일 없음 {m})')
            raise RuntimeError('attachment missing')
        data = _validate_artifact_safe(p)
        ext = p.suffix.lower()
        if as_voice and ext in ('.mp3', '.ogg', '.oga', '.wav', '.aac', '.flac', '.m4a', '.opus', '.webm'):
            try:
                r.send_voice(tg, chat_id, thread_id, reply_to, path=p)
                continue
            except Exception:
                r.log.warning('voice conversion failed')
        params = dict(chat_id=chat_id, message_thread_id=thread_id)
        if data is not None:
            params['_data'] = data
        try:
            if ext == '.mp4':
                result = _upload_video(tg, p, **params)
            else:
                method, field = (('sendPhoto', 'photo') if ext in ('.png', '.jpg', '.jpeg', '.webp')
                                 else ('sendDocument', 'document'))
                result = tg.upload(method, field, p, **params)
            if not result.get('ok'):
                raise RuntimeError()
        except Exception as e:
            r.log.warning('upload fail %s', type(e).__name__)
            raise


def typing_loop(tg, chat_id, thread_id, stop, pause_fn=None):
    while not stop.is_set():
        if not _is_flooded(chat_id) and not (pause_fn and pause_fn()):
            try:
                resp = tg.call('sendChatAction', chat_id=chat_id, message_thread_id=thread_id, action='typing', _to=10)
                _note_flood(chat_id, resp)
            except Exception:
                pass
        stop.wait(5.0)


def card(tg, room, mid=None, label='진행 중…', final=False):
    chat, tid = map(int, room.split(':'))
    if not final and _is_flooded(chat):
        return mid
    resp = None
    err_name = ''
    try:
        if mid is not None:
            resp = tg.call('editMessageText', chat_id=chat, message_id=mid, text=label, _to=5)
            if resp.get('ok') is True:
                return mid
            desc = str(resp.get('description') or '')
            if 'message is not modified' in desc.lower():
                return mid
            _note_flood(chat, resp)
        else:
            resp = tg.call('sendMessage', chat_id=chat, message_thread_id=tid or None, text=label, _to=5)
            if resp.get('ok') is True:
                return resp['result']['message_id']
            _note_flood(chat, resp)
    except Exception as exc:
        err_name = type(exc).__name__
    if err_name:
        r.log.warning('card update failed exc=%s', err_name)
    elif isinstance(resp, dict):
        desc = str(resp.get('description') or '')[:120]
        if r.SECRET.search(desc):
            desc = '<redacted>'
        r.log.warning('card update failed code=%s desc=%s', resp.get('error_code'), desc)
    else:
        r.log.warning('card update failed')


def finish(tg, room, mid, status):
    chat = int(room.split(':')[0])
    if mid and r.card(tg, room, mid, status, final=True):
        return
    if _is_flooded(chat):
        return
    r.card(tg, room, label=status, final=True)


def register_bot_commands(tg):
    cmds = [
        {'command': 'model', 'description': '모델 선택'},
        {'command': 'reasoning', 'description': '추론 강도 설정'},
        {'command': 'new', 'description': '새 세션 (최근 1시간 유지)'},
        {'command': 'reset', 'description': '방 세션·대화 완전 초기화'},
        {'command': 'compact', 'description': '대화 요약 압축'},
        {'command': 'usage', 'description': '토큰·구독 한도 확인'},
        {'command': 'status', 'description': '현재 방·작업 상태'},
        {'command': 'bg', 'description': '백그라운드 서브에이전트 확인·중단'},
        {'command': 'stop', 'description': '실행 중인 작업 중단'},
        {'command': 'grant', 'description': '방 권한 부여·회수 (답장/ID)'},
        {'command': 'grants', 'description': '이 방 권한 목록'},
        {'command': 'share', 'description': '이 토픽방 대화 공유 켜기·끄기'},
        {'command': 'memory', 'description': '저장된 기억 보기·삭제·추가'},
        {'command': 'update', 'description': '최신 버전 업데이트 및 안전 재시작'},
        {'command': 'restart', 'description': 'Taemong-gateway 안전 재시작'},
        {'command': 'help', 'description': '명령어 도움말'},
    ]
    try:
        tg.call('setMyCommands', commands=cmds, _to=5)
    except Exception:
        pass
