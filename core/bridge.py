#!/usr/bin/env python3
"""Zero-polling Telegram bridge forwarding only whitelisted test topic(s) from Hermes."""
import hashlib
import argparse, fcntl, json, os, socket, socketserver, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay as r


class CaptureBot:
    """Drop-in Bot transport that collects outgoing payloads instead of calling Telegram."""

    def __init__(self):
        self.events = []
        self._mid = 1000

    def call(self, method, **kw):
        self.events.append({'method': method, 'params': kw})
        if method in ('sendMessage', 'editMessageText'):
            self._mid += 1
            return {'ok': True, 'result': {'message_id': self._mid}}
        return {'ok': True, 'result': {}}

    def upload(self, method, field, path, **kw):
        self.events.append({'method': method, 'field': field, 'path': str(path), 'params': kw})
        self._mid += 1
        return {'ok': True, 'result': {'message_id': self._mid}}


def bridge_topics(conf=None):
    cfg = r.CONF if conf is None else conf
    raw = cfg.get('bridge_topics', [])
    if not isinstance(raw, list):
        return set()
    return {int(x) for x in raw if type(x) is int and x > 0}


def bridge_active(conf=None, data_dir=None):
    cfg = r.CONF if conf is None else conf
    dd = r.DATA if data_dir is None else Path(data_dir)
    return cfg.get('bridge_enabled', True) is True and not (dd / 'bridge.disabled').exists()


def normalize_update(raw):
    if not isinstance(raw, dict):
        raise ValueError('update must be JSON object')
    has_uid = 'update_id' in raw and type(raw.get('update_id')) is int
    if 'message' in raw or 'edited_message' in raw or 'callback_query' in raw:
        u = dict(raw)
    elif 'chat_id' in raw and 'text' in raw:
        tid = raw.get('thread_id')
        u = {
            'message': {
                'message_id': int(raw.get('message_id', time.time_ns() % 10**9)),
                'chat': {'id': int(raw['chat_id']), 'type': raw.get('chat_type', 'supergroup')},
                'from': {'id': int(raw.get('user_id', r.OWNER)), 'is_bot': bool(raw.get('is_bot', False)), 'username': str(raw.get('username', 'user'))},
                'is_topic_message': bool(tid),
                'message_thread_id': tid,
                'text': str(raw['text']),
            },
        }
        if has_uid:
            u['update_id'] = raw['update_id']
        if raw.get('reply_to_text'):
            u['message']['reply_to_message'] = {'text': str(raw['reply_to_text'])}
    else:
        raise ValueError('unsupported update payload')
    # Forwarders may flatten an edit or retain the ordinary message envelope.
    msg = u.get('message')
    if isinstance(msg, dict) and 'edited_message' not in u and 'callback_query' not in u:
        stamp = msg.get('edit_date') or raw.get('edit_date')
        if stamp or raw.get('edited') is True or raw.get('_edited') is True or msg.get('_edited') is True:
            revised = dict(u.pop('message'))
            if stamp:
                revised['edit_date'] = stamp
            u['edited_message'] = revised
    if 'update_id' not in u or type(u.get('update_id')) is not int:
        message = u.get('message') or u.get('edited_message') or {}
        if 'callback_query' in u:
            identity = ['callback', u['callback_query'].get('id')]
        elif message.get('message_id') is not None:
            identity = [message.get('chat', {}).get('id'), message['message_id'],
                        message if 'edited_message' in u else None]
        else:
            identity = u
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()
        u['update_id'] = -1 - (int.from_bytes(digest[:8], 'big') >> 1)
    return u


def bridge_allows(raw_update, conf=None, data_dir=None):
    if not bridge_active(conf, data_dir):
        return False, 'bridge_disabled', None
    try:
        u = normalize_update(raw_update)
    except ValueError:
        return False, 'invalid_payload', None
    if 'callback_query' in u:
        msg = (u.get('callback_query') or {}).get('message') or {}
    elif 'message' in u:
        msg = u.get('message') or {}
    elif 'edited_message' in u:
        msg = u.get('edited_message') or {}
    else:
        return False, 'unsupported_update_type', None
    chat_id = (msg.get('chat') or {}).get('id')
    tid = msg.get('message_thread_id')
    allowed_chats = {str(c) for c in (r.CONF if conf is None else conf).get('allowed_chats', [])}
    owner = str((r.CONF if conf is None else conf).get('owner_id', r.OWNER))
    if chat_id is None or str(chat_id) not in (allowed_chats | {owner}):
        return False, 'unauthorized_chat', u
    if type(tid) is not int or tid not in bridge_topics(conf):
        return False, 'non_bridge_topic', u
    return True, 'ok', u


def process_update_sync(raw_update, tg=None, managed=True):
    """Run one forwarded update synchronously with zero Telegram getUpdates polling."""
    ok, reason, u = bridge_allows(raw_update)
    if not ok:
        return {'ok': True, 'handled': False, 'fallback_to_hermes': True, 'reason': reason}
    prev_managed = r.control.managed
    r.control.managed = bool(managed)
    cap = CaptureBot() if tg is None else None
    bot = tg or cap
    try:
        if not r.enqueue([u], bridge=True):
            return {'ok': True, 'handled': True, 'dispatched': False, 'fallback_to_hermes': False}
        cb_flag = 1 if 'callback_query' in u else 0
        # Dispatch callbacks or queued topic messages (check priority cb=2 first if /stop//steer).
        ran = r.dispatch_one(bot, cb=2, only_id=u['update_id'])
        if ran and cb_flag == 0:
            # An edited_message on cb=2 may have re-queued itself to cb=0 if original task already ended.
            r.dispatch_one(bot, cb=0, only_id=u['update_id'])
        elif not ran:
            ran = r.dispatch_one(bot, cb=cb_flag, only_id=u['update_id'])
        res = {'ok': True, 'handled': True, 'dispatched': bool(ran), 'fallback_to_hermes': False}
        if cap is not None:
            res['replies'] = cap.events
        return res
    finally:
        r.control.managed = prev_managed


def enqueue_update_async(raw_update):
    """Queue a forwarded update onto running serve workers without polling Telegram."""
    ok, reason, u = bridge_allows(raw_update)
    if not ok:
        return {'ok': True, 'handled': False, 'fallback_to_hermes': True, 'reason': reason}
    r.enqueue([u], bridge=True)
    return {'ok': True, 'handled': True, 'queued': True, 'fallback_to_hermes': False}


class BridgeSocketHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        try:
            line = self.rfile.readline(262144)
            req = json.loads(line.decode('utf-8'))
            resp = enqueue_update_async(req)
        except Exception as exc:
            resp = {'ok': False, 'handled': False, 'fallback_to_hermes': True, 'reason': type(exc).__name__}
        self.wfile.write((json.dumps(resp, ensure_ascii=False) + '\n').encode('utf-8'))


def serve():
    """Run worker threads + approval/bridge Unix sockets; NEVER calls getUpdates."""
    tok = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not tok:
        raise SystemExit('TELEGRAM_BOT_TOKEN required for bridge serve')
    with (r.DATA / 'bridge.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r.recover_inbound()
        r.control.managed = True
        tg = r.TG(tok)
        me = tg.call('getMe')
        if me.get('ok') is not True or not me.get('result', {}).get('id'):
            raise RuntimeError('bot identity unavailable')
        r.BOT_ID = me['result']['id']
        r.start_delivery_worker(tg)
        r.listen(tg)
        for cb in [2, True] + [False] * max(1, r.MAX_PAR):
            threading.Thread(target=r.consume, args=(tg, cb), daemon=True).start()
        sock_path = r.DATA / 'bridge.sock'
        if sock_path.is_socket():
            sock_path.unlink()
        srv = socketserver.ThreadingUnixStreamServer(str(sock_path), BridgeSocketHandler)
        sock_path.chmod(0o600)
        r.log.info('bridge listening topics=%s (no polling)', sorted(bridge_topics()))
        try:
            srv.serve_forever()
        finally:
            srv.server_close()
            if sock_path.is_socket():
                sock_path.unlink()


def send_to_socket(raw_json):
    sock_path = r.DATA / 'bridge.sock'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(str(sock_path))
        s.sendall((raw_json.strip() + '\n').encode('utf-8'))
        data = b''
        while not data.endswith(b'\n'):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        return json.loads(data.decode('utf-8'))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('serve')
    sub.add_parser('status')
    ev = sub.add_parser('forward')
    ev.add_argument('--stdin', action='store_true')
    ev.add_argument('--event-json', default='')
    ev.add_argument('--capture', action='store_true')
    args = p.parse_args()
    if args.cmd == 'status':
        print(json.dumps({
            'active': bridge_active(),
            'topics': sorted(bridge_topics()),
            'socket_present': (r.DATA / 'bridge.sock').is_socket(),
            'disabled_flag': (r.DATA / 'bridge.disabled').exists(),
        }, ensure_ascii=False))
        return
    if args.cmd == 'serve':
        serve()
        return
    raw_txt = sys.stdin.read() if args.stdin else args.event_json
    payload = json.loads(raw_txt)
    ok, reason, u = bridge_allows(payload)
    if not ok:
        print(json.dumps({'ok': True, 'handled': False, 'fallback_to_hermes': True, 'reason': reason}, ensure_ascii=False))
        return
    if not args.capture and (r.DATA / 'bridge.sock').is_socket():
        print(json.dumps(send_to_socket(json.dumps(u, ensure_ascii=False)), ensure_ascii=False))
        return
    tok = os.environ.get('TELEGRAM_BOT_TOKEN')
    tg = None if (args.capture or not tok) else r.TG(tok)
    print(json.dumps(process_update_sync(u, tg=tg), ensure_ascii=False))


if __name__ == '__main__':
    main()
