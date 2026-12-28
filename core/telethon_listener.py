#!/usr/bin/env python3
"""Read-only Telethon listener that forwards peer-bot mentions/replies into relay.py's inbound queue.

Never sends, edits, or deletes Telegram messages.
"""
import argparse
import asyncio
from contextlib import closing, contextmanager
import hashlib
import io
import secrets
import json
import logging
import os
import re
import sqlite3
import sys
import time
from store import redact_chat
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / 'data'
DEFAULT_ENV = DATA_DIR / 'telethon.env'
DEFAULT_SESSION = DATA_DIR / 'telethon_readonly'
DEFAULT_DB = DATA_DIR / 'state.db'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [telethon-listener] %(levelname)s %(message)s',
)
log = logging.getLogger('telethon_listener')


def load_env_file(path: Path):
    if not path.exists():
        return
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def parse_id_set(raw: str) -> set[int]:
    out = set()
    for part in (raw or '').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return out


def make_update_id(chat_id: int, message_id: int) -> int:
    digest = hashlib.sha256(f'telethon:{chat_id}:{message_id}'.encode()).digest()
    return -1 - (int.from_bytes(digest[:8], 'big') >> 1)


def _seen_update(db_path: Path, uid: int) -> bool:
    """Skip unnecessary media downloads. enqueue_inbound still handles races."""
    uri = db_path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        return bool(conn.execute(
            "select exists(select 1 from inbound where id=?) or "
            "exists(select 1 from retired where kind='inbound' and name='' and number=?)",
            (uid, uid),
        ).fetchone()[0])


def enqueue_inbound(db_path: Path, update: dict) -> bool:
    uid = update['update_id']
    conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=rw', uri=True, timeout=10)
    try:
        conn.execute('BEGIN IMMEDIATE')
        retired = conn.execute(
            "select 1 from retired where kind='inbound' and name='' and number=?",
            (uid,),
        ).fetchone()
        if retired:
            conn.rollback()
            return False
        cur = conn.execute(
            "insert or ignore into inbound(id,payload,cb,state) values(?,?,0,'queued')",
            (uid, json.dumps(update, ensure_ascii=False)),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


STATUS_ONLY_RE = re.compile(
    r'^(?:'
    r'\([^()]{1,24}\)'
    r'|\[[^\[\]]{1,24}\]'
    r'|[⏳⌛🔄💭⚙️🛠🔍📡🧠📝🤖\s]*'
    r'(?:대기|대기\s*중|생각\s*중|처리\s*중|작업\s*중|생성\s*중|응답\s*생성\s*중|답변\s*생성\s*중|'
    r'분석\s*중|확인\s*중|검색\s*중|읽는\s*중|준비\s*중|실행\s*중|로딩\s*중|진행\s*중|'
    r'loading|thinking|working|typing|processing|generating|queued|pending)'
    r'[\s\.\!\…·]*'
    r')$',
    re.I,
)
PROGRESS_LINE_RE = re.compile(
    r'(?:^|\n)\s*(?:[⏳⌛🔄💭⚙️🛠🔍📡🧠]\s*)?'
    r'(?:\(대기\)|(?:대기|생각|처리|작업|생성|진행|실행|분석|준비|확인|검색|로딩)\s*중(?:입니다|이에요|이야)?|'
    r'상태\s*:\s*(?:대기|진행|실행|처리|생성)|'
    r'loading|thinking|working|processing|generating|queued|pending)'
    r'(?:[\s\.\!\…·\(\)]|$)',
    re.I,
)


def is_status_or_progress_text(text: str, bot_username: str) -> bool:
    mention_re = re.compile(r'(?<!\w)@' + re.escape(bot_username) + r'\b', re.I)
    cleaned = mention_re.sub('', text or '').strip()
    if not cleaned:
        return True
    if '▍' in cleaned or '▌' in cleaned or '⏱ 작업 중' in cleaned or '⏳ 작업 중' in cleaned:
        return True
    if STATUS_ONLY_RE.match(cleaned):
        return True
    if len(cleaned) <= 120 and all(PROGRESS_LINE_RE.match(line) for line in cleaned.splitlines() if line.strip()):
        return True
    return False


def extract_thread_id(msg) -> int | None:
    reply_to = getattr(msg, 'reply_to', None)
    if not reply_to:
        return None
    if getattr(reply_to, 'forum_topic', False):
        return getattr(reply_to, 'reply_to_top_id', None) or getattr(reply_to, 'reply_to_msg_id', None)
    return getattr(reply_to, 'reply_to_top_id', None)


async def run_listener(auth_only: bool = False, qr_auth: bool = False):
    from telethon import TelegramClient, events
    from telethon.errors import SessionPasswordNeededError
    load_env_file(Path(os.environ.get('TG_ENV_FILE', str(DEFAULT_ENV))))

    api_id_raw = os.environ.get('TG_API_ID', '').strip()
    api_hash = os.environ.get('TG_API_HASH', '').strip()
    if not api_id_raw or not api_hash:
        log.error('TG_API_ID and TG_API_HASH are required (set env or %s)', DEFAULT_ENV)
        sys.exit(2)

    api_id = int(api_id_raw)
    session_path = os.environ.get('TG_SESSION_PATH', str(DEFAULT_SESSION))
    db_path = Path(os.environ.get('TG_STATE_DB', str(DEFAULT_DB)))
    bot_username = os.environ.get('TG_BOT_USERNAME', '').lstrip('@').lower()
    allowed_chats = parse_id_set(os.environ.get('TG_PEER_CHAT_IDS', ''))
    peer_bot_ids = parse_id_set(os.environ.get('TG_PEER_BOT_IDS', '9082044338,8853300813'))
    cooldown_sec = float(os.environ.get('TG_PEER_COOLDOWN_SEC', '1'))

    os.umask(0o077)
    if not (auth_only or qr_auth) and not peer_bot_ids and os.environ.get('TG_PEER_ANY_BOT', '1') == '0':
        # Configuration error: exit 2 so systemd does not restart forever.
        log.error('TG_PEER_BOT_IDS is empty; peer listener stays off')
        raise SystemExit(2)
    client = TelegramClient(session_path, api_id, api_hash)
    if qr_auth:
        import getpass
        import qrcode
        await client.connect()
        if not await client.is_user_authorized():
            qr_login = await client.qr_login()
            print('\n=== 텔레그램 앱 > 설정 > 기기 > 데스크톱 기기 연결로 아래 QR 스캔 ===\n')
            qr = qrcode.QRCode(border=1)
            qr.add_data(qr_login.url)
            qr.print_ascii(invert=True)
            print('스캔 대기 중...')
            try:
                await qr_login.wait(timeout=120)
            except SessionPasswordNeededError:
                pw = getpass.getpass('2단계 인증 비밀번호 입력: ')
                await client.sign_in(password=pw)
    elif auth_only:
        await client.start()
    else:
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            log.error('Local QR sign-in required before listener startup')
            raise SystemExit(2)
    log.info('Authenticated (read-only mode)')

    if auth_only or qr_auth:
        await client.disconnect()
        log.info('Session saved to %s.session', session_path)
        return

    handler = make_handler(db_path, bot_username, allowed_chats, peer_bot_ids, cooldown_sec,
                           parse_id_set(os.environ.get('TG_PEER_TOPIC_IDS', '')))
    client.add_event_handler(handler, events.NewMessage(incoming=True))
    client.add_event_handler(handler, events.MessageEdited(incoming=True))
    room_sock_path = Path(os.environ.get('TG_ROOM_INFO_SOCK', str(db_path.resolve().parent / 'room_info.sock')))
    info_server = None
    try:
        info_server = await start_room_info_server(client, room_sock_path, allowed_chats, db_path)
        log.info('Room info socket ready (read-only)')
    except Exception as exc:
        log.warning('Room info socket unavailable (%s)', type(exc).__name__)
    log.info('Listening for peer mentions and direct replies')
    try:
        await client.run_until_disconnected()
    finally:
        if info_server is not None:
            info_server.close()
            try:
                await info_server.wait_closed()
            except Exception:
                pass
            try:
                if room_sock_path.exists() and not room_sock_path.is_symlink():
                    room_sock_path.unlink(missing_ok=True)
            except Exception:
                pass


PHOTO_LIMIT = 3_500_000


class PhotoBuffer(io.BytesIO):
    def write(self, chunk):
        if self.tell() + len(chunk) > PHOTO_LIMIT:
            raise ValueError('Peer photo too large')
        return super().write(chunk)


def _photo_path(db_path, msg, token):
    if not isinstance(token, str) or not re.fullmatch('[a-f0-9]{32}', token):
        raise ValueError('Invalid peer photo reference')
    inbox = Path(db_path).resolve().parent / 'inbox'
    if inbox.is_symlink():
        raise ValueError('Invalid inbox')
    uid = make_update_id(int(msg['chat']['id']), int(msg['message_id']))
    return inbox / f'peer{uid}_{token}.jpg'


async def _save_photo(db_path, msg, source):
    buffer = PhotoBuffer()
    await asyncio.wait_for(source.download_media(file=buffer), timeout=30)
    data = buffer.getvalue()
    if not data.startswith(b'\xff\xd8\xff') or not data.endswith(b'\xff\xd9'):
        raise ValueError('Invalid peer photo')
    token = secrets.token_hex(16)
    path = _photo_path(db_path, msg, token)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    msg['_peer_photo'] = token
    return path


@contextmanager
def peer_photo(db_path, msg, inbox):
    """Expose a listener-owned JPEG only while the guest model processes it."""
    if '_peer_photo' not in msg:
        yield []
        return
    path = _photo_path(db_path, msg, msg['_peer_photo'])
    if (path.parent != Path(inbox) or path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1
            or not 0 < path.stat().st_size <= PHOTO_LIMIT):
        raise ValueError('Invalid peer photo')
    try:
        yield [path]
    finally:
        path.unlink(missing_ok=True)


_RELAY_CHATS = {'mtime': None, 'ids': frozenset()}


def _relay_chats(db_path):
    """Chats the relay itself allows (routes.json next to state.db); re-read when it changes."""
    path = Path(db_path).parent / 'routes.json'
    try:
        mtime = path.stat().st_mtime
        if mtime != _RELAY_CHATS['mtime']:
            ids = json.loads(path.read_text()).get('allowed_chats') or []
            _RELAY_CHATS.update(mtime=mtime, ids=frozenset(int(i) for i in ids))
    except Exception:
        pass
    return _RELAY_CHATS['ids']


def make_handler(db_path, bot_username, allowed_chats, peer_bot_ids, cooldown_sec, allowed_topics=(),
                 any_bot=None, require_mention=None):
    if any_bot is None:
        any_bot = os.environ.get('TG_PEER_ANY_BOT', '1') != '0'
    if require_mention is None:
        require_mention = os.environ.get('TG_PEER_REQUIRE_MENTION', '0') == '1'
    mention_re = re.compile(r'(?<!\w)@' + re.escape(bot_username) + r'\b', re.I)
    last_by_room = {}
    locks = {}

    async def on_new_message(event):
        msg = event.message
        if not msg:
            return
        chat_id = event.chat_id
        if not chat_id or chat_id >= 0 or (allowed_chats and chat_id not in allowed_chats
                                           and chat_id not in _relay_chats(db_path)):
            return
        tid = extract_thread_id(msg)
        if allowed_topics and (tid or 0) not in allowed_topics:
            return

        sender = await event.get_sender()
        if not sender or not getattr(sender, 'bot', False):
            return
        sender_id = int(sender.id)
        if sender_id not in peer_bot_ids and not any_bot:
            return

        text = msg.raw_text or ''
        photo = getattr(msg, 'photo', None)
        if (not photo and not text.strip()) or text.strip().startswith('/') or '[relay:end]' in text:
            return

        mentioned = bool(mention_re.search(text))
        if (not photo or mention_re.sub('', text).strip()) and is_status_or_progress_text(text, bot_username):
            return

        reply_payload = None
        if not mentioned:
            if require_mention:
                return
            if msg.is_reply:
                try:
                    replied = await event.get_reply_message()
                    target = await replied.get_sender() if replied else None
                    if (target and getattr(target, 'bot', False)
                            and (target.username or '').lower() == bot_username):
                        reply_payload = {
                            'message_id': replied.id,
                            'from': {'id': int(target.id), 'is_bot': True, 'username': bot_username},
                        }
                except Exception as exc:
                    log.warning('Reply lookup failed (%s)', type(exc).__name__)
        if not mentioned and not reply_payload:
            return

        room = (chat_id, tid, sender_id)
        now = time.time()

        tg_msg = {
            'message_id': msg.id,
            'date': int(msg.date.timestamp()) if msg.date else int(now),
            'chat': {'id': int(chat_id), 'type': 'supergroup'},
            'from': {
                'id': sender_id,
                'is_bot': True,
                'username': getattr(sender, 'username', '') or '',
                'first_name': getattr(sender, 'first_name', '') or '',
            },
            'text': redact_chat(text),
        }
        if tid:
            tg_msg['is_topic_message'] = True
            tg_msg['message_thread_id'] = int(tid)
        if reply_payload:
            tg_msg['reply_to_message'] = reply_payload

        update = {
            'update_id': make_update_id(int(chat_id), int(msg.id)),
            'message': tg_msg,
        }
        # Pace distinct messages instead of silently dropping the second one.
        # Keep duplicate status/reply loops suppressed per sender and topic.
        # Identical short replies to different requests are separate answers.
        reply_id = (reply_payload or {}).get('message_id')
        if not reply_id and msg.is_reply:
            reply_id = getattr(msg.reply_to, 'reply_to_msg_id', None)
        signature = (hashlib.sha256(text.encode()).digest(), getattr(photo, 'id', None), reply_id)
        async with locks.setdefault(room, asyncio.Lock()):
            if photo and await asyncio.to_thread(_seen_update, db_path, update['update_id']):
                return False
            if room in last_by_room:
                previous, stamp = last_by_room[room]
                remaining = cooldown_sec - (time.monotonic() - stamp)
                if remaining > 0:
                    if previous == signature:
                        return False
                    await asyncio.sleep(remaining)
            path = None
            if photo:
                try:
                    path = await _save_photo(db_path, tg_msg, msg)
                    tg_msg['text'] = (tg_msg['text'] + ' [사진 첨부]').strip()
                except Exception as exc:
                    log.warning('Peer photo unavailable (%s)', type(exc).__name__)
                    tg_msg['text'] += ' [사진 수신 실패]'
            inserted = False
            try:
                inserted = enqueue_inbound(db_path, update)
            finally:
                if path and not inserted:
                    path.unlink(missing_ok=True)
            if inserted:
                last_by_room[room] = signature, time.monotonic()
                log.info('Peer message queued')
            return inserted

    return on_new_message


async def _resolve_custom_emoji_alt(client, emoji_id, emoji_cache):
    if not emoji_id:
        return ''
    eid = int(emoji_id)
    if eid in emoji_cache:
        return emoji_cache[eid]
    alt = ''
    try:
        from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest
        from telethon.tl.types import DocumentAttributeCustomEmoji
        docs = await asyncio.wait_for(client(GetCustomEmojiDocumentsRequest(document_id=[eid])), timeout=4)
        for doc in (docs or []):
            for attr in (getattr(doc, 'attributes', None) or []):
                if isinstance(attr, DocumentAttributeCustomEmoji) and getattr(attr, 'alt', ''):
                    alt = str(attr.alt)
                    break
            if alt:
                break
    except Exception:
        alt = ''
    emoji_cache[eid] = alt
    return alt


def _build_forum_topics_request(entity, tid):
    from telethon.tl.functions.messages import GetForumTopicsByIDRequest
    return GetForumTopicsByIDRequest(peer=entity, topics=[tid])


async def fetch_room_info_telethon(client, chat_id, topic_id, allowed_chats, cache,
                                   *, emoji_cache=None, ttl_s=120.0, error_ttl_s=30.0):
    """Read-only Telethon lookup for a single allowed group/supergroup and optional topic."""
    try:
        cid = int(chat_id)
        tid = int(topic_id or 0)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'invalid_id'}
    if cid >= 0 or tid < 0:
        return {'ok': False, 'error': 'invalid_scope'}
    if allowed_chats and cid not in allowed_chats:
        return {'ok': False, 'error': 'forbidden'}

    now = time.monotonic()
    key = (cid, tid)
    entry = cache.get(key)
    if entry and now < entry['expires']:
        return entry['data']

    stale = entry['data'] if entry and entry['data'].get('ok') else None
    try:
        entity = await asyncio.wait_for(client.get_entity(cid), timeout=5)
        chat_title = str(getattr(entity, 'title', '') or '')
        is_forum = bool(getattr(entity, 'forum', False))
        photo = getattr(entity, 'photo', None)
        has_photo = bool(photo and getattr(photo, 'photo_id', None))
        topic_title = ''
        topic_icon = ''
        topic_icon_color = None
        topic_icon_emoji_id = None

        if tid > 0 and is_forum:
            res = await asyncio.wait_for(
                client(_build_forum_topics_request(entity, tid)),
                timeout=5,
            )
            topics = getattr(res, 'topics', None) or []
            for t in topics:
                if getattr(t, 'id', None) == tid:
                    topic_title = str(getattr(t, 'title', '') or '')
                    topic_icon_color = getattr(t, 'icon_color', None)
                    topic_icon_emoji_id = getattr(t, 'icon_emoji_id', None)
                    break
            if topic_icon_emoji_id and emoji_cache is not None:
                topic_icon = await _resolve_custom_emoji_alt(client, topic_icon_emoji_id, emoji_cache)

        data = {
            'ok': True,
            'chat_id': cid,
            'topic_id': tid,
            'chat_title': chat_title,
            'is_forum': is_forum,
            'has_photo': has_photo,
            'topic_title': topic_title,
            'topic_icon': topic_icon,
            'topic_icon_color': topic_icon_color if isinstance(topic_icon_color, int) else None,
        }
        cache[key] = {'data': data, 'expires': now + max(5.0, float(ttl_s))}
        return data
    except Exception as exc:
        log.warning('Room info lookup failed (%s)', type(exc).__name__)
        result = stale if stale is not None else {'ok': False, 'error': 'lookup_failed'}
        cache[key] = {'data': result, 'expires': now + max(5.0, float(error_ttl_s))}
        return result


async def start_room_info_server(client, sock_path, allowed_chats, db_path, *, ttl_s=120.0):
    """Serve read-only room metadata over a 0600 Unix domain socket."""
    path = Path(sock_path)
    if path.is_symlink():
        raise ValueError('Refusing symlink room_info socket')
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.exists():
        path.unlink(missing_ok=True)
    cache = {}
    emoji_cache = {}
    sem = asyncio.Semaphore(4)

    async def handle_conn(reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=3)
            if not raw or len(raw) > 1024:
                resp = {'ok': False, 'error': 'bad_request'}
            else:
                req = json.loads(raw.decode('utf-8', errors='replace'))
                if not isinstance(req, dict) or req.get('op') != 'room_info':
                    resp = {'ok': False, 'error': 'unsupported_op'}
                else:
                    eff_allowed = set(allowed_chats or ()) | set(_relay_chats(db_path))
                    async with sem:
                        resp = await fetch_room_info_telethon(
                            client,
                            req.get('chat_id'),
                            req.get('topic_id', 0),
                            eff_allowed,
                            cache,
                            emoji_cache=emoji_cache,
                            ttl_s=ttl_s,
                        )
            writer.write((json.dumps(resp, ensure_ascii=False) + '\n').encode('utf-8'))
            await asyncio.wait_for(writer.drain(), timeout=3)
        except Exception:
            try:
                writer.write(b'{"ok":false,"error":"internal"}\n')
                await asyncio.wait_for(writer.drain(), timeout=2)
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_unix_server(handle_conn, path=str(path))
    os.chmod(path, 0o600)
    return server


def main():
    parser = argparse.ArgumentParser(description='Read-only Telethon peer-bot listener for taemong-gateway')
    parser.add_argument('--auth', action='store_true', help='Authenticate once via phone code and save session file')
    parser.add_argument('--qr', action='store_true', help='Authenticate once via QR code and save session file')
    args = parser.parse_args()
    if (args.auth or args.qr) and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error('Use an interactive local terminal for sign-in')
    asyncio.run(run_listener(auth_only=args.auth, qr_auth=args.qr))


if __name__ == '__main__':
    main()
