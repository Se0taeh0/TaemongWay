"""Offline unit & handler tests for dashboard.py (no network sockets)."""
import _paths
import io
import json
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from email.message import Message
from unittest.mock import Mock, patch

import dashboard


def _invoke_handler(handler_cls, method, path, headers=None, body=b'', default_host='127.0.0.1:8787'):
    """Run BaseHTTPRequestHandler in-memory without creating a real socket."""
    raw_headers = dict(headers or {})
    if default_host and not any(k.lower() == 'host' for k in raw_headers):
        raw_headers['Host'] = default_host
    if isinstance(body, str):
        body = body.encode('utf-8')
    if body and not any(k.lower() == 'content-length' for k in raw_headers):
        raw_headers['Content-Length'] = str(len(body))
    buf = io.BytesIO()
    h = handler_cls.__new__(handler_cls)
    h.command = method
    h.path = path
    h.request_version = 'HTTP/1.1'
    h.requestline = f'{method} {path} HTTP/1.1'
    msg = Message()
    for k, v in raw_headers.items():
        msg[k] = v
    h.headers = msg
    h.rfile = io.BytesIO(body)
    h.wfile = buf
    h.client_address = ('127.0.0.1', 0)
    h.server = None
    h._headers_buffer = []
    h.responses = handler_cls.responses
    if method == 'GET':
        h.do_GET()
    elif method == 'POST':
        h.do_POST()
    raw = buf.getvalue().decode('utf-8', errors='replace')
    head, _, resp_body = raw.partition('\r\n\r\n')
    status_line = head.splitlines()[0]
    status_code = int(status_line.split()[1])
    resp_headers = {}
    for ln in head.splitlines()[1:]:
        if ':' in ln:
            k, v = ln.split(':', 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.data = self.base / 'data'
        self.data.mkdir()

    def _seed_full(self):
        now = time.time()
        today = str(dashboard.datetime.datetime.now(dashboard.KST).date())
        (self.data / 'routes.json').write_text(json.dumps({
            'owner_id': 1,
            'allowed_chats': [-2, -4],
            'guest_chat': -4,
            'default': {'engine': 'codex', 'model': 'gpt-5'},
            'rooms': {'10': {'name': 'DevRoom', 'engine': 'agy', 'model': 'gemini-4-neon-high'}},
            'share_rooms': ['-2:10'],
            'job_rooms': {'daily': '-2:10'},
        }))
        (self.base / 'jobs.json').write_text(json.dumps({
            'jobs': [{'id': 'j1', 'name': 'daily', 'schedule': {'expr': '59 23 * * *'}, 'model': 'sonnet', 'script': None, 'no_agent': False}]
        }))
        qdir = self.data / 'quota'
        qdir.mkdir()
        (qdir / 'agy-A.json').write_text(json.dumps({
            'provider': 'agy', 'account': 'A', 'remaining_pct': 64.0, 'as_of': now, 'reset_at': now + 7200, 'source': 'agy_cli'
        }))
        adir = self.data / 'assets' / '-2:10:owner-1'
        (adir / 'memories').mkdir(parents=True)
        (adir / 'skills' / 'deploy-check').mkdir(parents=True)
        (adir / 'memories' / 'notes.md').write_text('Backup note with secret token=sk-supersecretvalue1234567890')
        (adir / 'skills' / 'deploy-check' / 'SKILL.md').write_text('Run offline tests before restart')
        (self.data / 'relay.log').write_text('INFO started\nWARN leak Bearer eyJhbGciOiJIUzI1NiJ9.payload\n')

        with sqlite3.connect(self.data / 'state.db') as db:
            db.executescript("""
                create table sessions(room text, engine text, session_id text, updated real);
                create table kv(k text primary key, v text);
                create table inbound(id int, payload text, cb int, state text, tries int, ready real, finished real);
                create table runs(job text, slot int, state text, attempts int, deadline real, token text);
                create table usage(day text, model text, room text, ts real, inputs int, outputs int, account text);
                create table shared_work(owner text, grp text, room text, ts real, engine text, model text, req text, ans text, decisions text, artifacts text, verify text, pending text, shared_ok int);
                create table tasks(room text, n int, uid int, state text, mode text);
                create table journal(room text, n int, event text, at real);
                create table reply_queue(uid int, scope text, chat int, topic int, reply int, parts text, state text, attempts int, due real, created real);
            """)
            db.execute("insert into kv values('mode:-2:10:owner-1','auto')")
            db.execute("insert into sessions values('-2:10:owner-1','agy','sess-1234',?)", (now,))
            db.execute("insert into tasks values('-2:10:owner-1',1,100,'success','auto')")
            db.execute("insert into tasks values('-2:10:owner-1',2,101,'running','auto')")
            db.execute("insert into journal values('-2:10:owner-1',1,'running',?)", (now - 10,))
            db.execute("insert into journal values('-2:10:owner-1',1,'success',?)", (now - 4,))
            db.execute("insert into journal values('-2:10:owner-1',2,'running',?)", (now - 2,))
            db.execute("insert into usage values(?,'agy:gemini-4-neon-high','-2:10',?,1200,300,'A')", (today, now))
            db.execute("insert into runs values('j1',1700000000,'done',1,1700000100,'t')")
            db.execute("insert into shared_work values('1','-2','-2:10:owner-1',?,'agy','neon','check api','ok sk-abcdef1234567890abcd','dec','','','',1)", (now,))

        with sqlite3.connect(self.data / 'history.sqlite3') as db:
            db.execute('create table history(seq integer primary key, origin text, room text, ts real, role text, body text)')
            db.execute("insert into history values(1,'o1','-2:10:owner-1',?,'user','Find database backup')", (now - 30,))
            db.execute("insert into history values(2,'o2','-2:10:owner-1',?,'assistant','Done; bot token 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345')", (now - 20,))

    def test_empty_data_dir_graceful(self):
        dd = dashboard.DashboardData(self.base, self.data, 'fake.service')
        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            ov = dd.overview()
            self.assertEqual(ov['counts']['active_tasks'], 0)
            self.assertEqual(ov['quotas'], [])
            self.assertEqual(dd.rooms()['rooms'], [])
            self.assertEqual(dd.tasks()['tasks'], [])
            self.assertEqual(dd.usage()['daily'], [])
            self.assertEqual(dd.memory_and_history()['history'], [])
            self.assertEqual(dd.cron()['jobs'], [])
            self.assertEqual(dd.logs()['lines'], [])

    def test_full_data_and_secret_redaction(self):
        self._seed_full()
        dd = dashboard.DashboardData(self.base, self.data, 'fake.service')
        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            ov = dd.overview()
            self.assertEqual(ov['counts']['active_tasks'], 1)
            self.assertEqual(ov['counts']['today_calls'], 1)
            self.assertEqual(ov['counts']['today_in'], 1200)
            self.assertEqual(len(ov['quotas']), 1)
            self.assertEqual(ov['quotas'][0]['remaining_pct'], 64.0)

            rm = dd.rooms()['rooms']
            self.assertTrue(any('DevRoom' in x['label'] and x['mode'] == 'auto' for x in rm))

            tk = dd.tasks()['tasks']
            self.assertEqual(tk[0]['state'], 'running')
            self.assertEqual(tk[1]['duration_s'], 6.0)

            us = dd.usage()
            self.assertEqual(len(us['daily']), 1)
            self.assertEqual(us['by_model'][0]['model'], 'agy:gemini-4-neon-high')

            mh = dd.memory_and_history(query='')
            self.assertEqual(len(mh['memories']), 1)
            self.assertNotIn('sk-supersecretvalue', mh['memories'][0]['body'])
            self.assertIn('[REDACTED]', mh['memories'][0]['body'])
            self.assertEqual(len(mh['skills']), 1)
            self.assertNotIn('ABCDEFGHIJKLMNOPQRSTUVWXYZ', mh['history'][0]['body'])
            self.assertNotIn('sk-abcdef1234567890abcd', mh['shared_work'][0]['ans'])

            cr = dd.cron()['jobs']
            self.assertEqual(cr[0]['last_run']['state'], 'done')

            lg = dd.logs()
            self.assertEqual(lg['source'], 'relay.log')
            self.assertTrue(any('[REDACTED]' in ln for ln in lg['lines']))
            self.assertFalse(any('eyJhbGci' in ln for ln in lg['lines']))

    def test_http_handler_auth_headers_and_restart_guard(self):
        self._seed_full()
        dd = dashboard.DashboardData(self.base, self.data, 'fake.service', allow_control=False)
        hcls = dashboard.make_handler(dd, auth_token='secret-pin')

        # Unauthenticated API returns 401
        code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview')
        self.assertEqual(code, 401)

        # Unauthenticated HTML page returns 401 with login UI (no Set-Cookie)
        code, hdrs, body = _invoke_handler(hcls, 'GET', '/', {'Accept': 'text/html'})
        self.assertEqual(code, 401)
        self.assertIn('loginForm', body)
        self.assertNotIn('set-cookie', hdrs)

        # Query string ?token= login is eliminated and never authenticates
        code, hdrs, _ = _invoke_handler(hcls, 'GET', '/?token=secret-pin', {'Accept': 'text/html'})
        self.assertEqual(code, 401)
        self.assertNotIn('set-cookie', hdrs)
        code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview?token=secret-pin', {'Authorization': 'Bearer secret-pin'})
        self.assertEqual(code, 401)

        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            # POST /api/login with JSON token sets HttpOnly SameSite=Strict cookie
            code, hdrs, body = _invoke_handler(
                hcls, 'POST', '/api/login',
                {'Origin': 'http://127.0.0.1:8787', 'Sec-Fetch-Site': 'same-origin'},
                body=json.dumps({'token': 'secret-pin'}),
            )
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)['ok'])
            cookie = hdrs.get('set-cookie', '')
            self.assertIn('dash_token=secret-pin', cookie)
            self.assertIn('HttpOnly', cookie)
            self.assertIn('SameSite=Strict', cookie)

            # Cookie works for GET / and GET /api/overview
            code, hdrs, body = _invoke_handler(hcls, 'GET', '/', {'Cookie': 'dash_token=secret-pin'})
            self.assertEqual(code, 200)
            self.assertIn('Taemong-gateway', body)
            self.assertEqual(hdrs.get('x-frame-options'), 'DENY')
            self.assertEqual(hdrs.get('x-content-type-options'), 'nosniff')

            code, _, body = _invoke_handler(hcls, 'GET', '/api/overview', {'Authorization': 'Bearer secret-pin'})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['counts']['today_calls'], 1)

            # Control disabled -> 403 even with valid X-Dashboard-Token
            code, _, _ = _invoke_handler(hcls, 'POST', '/api/restart', {'X-Dashboard-Token': 'secret-pin'})
            self.assertEqual(code, 403)

        # Control enabled: empty auth_token must fail closed on POST /api/restart
        (self.base / 'ops').mkdir()
        (self.base / 'ops' / 'self_restart.sh').write_text('#!/bin/sh\necho ok\n')
        dd_ctrl = dashboard.DashboardData(self.base, self.data, 'fake.service', allow_control=True)
        hcls_empty = dashboard.make_handler(dd_ctrl, auth_token='')
        with patch.object(dashboard.subprocess, 'run', return_value=Mock(returncode=0, stdout='scheduled ok', stderr='')) as mrun:
            code, _, _ = _invoke_handler(hcls_empty, 'POST', '/api/restart')
            self.assertEqual(code, 403)
            mrun.assert_not_called()

        # Control enabled with token + valid CSRF + X-Dashboard-Token
        hcls_ctrl = dashboard.make_handler(dd_ctrl, auth_token='secret-pin')
        with patch.object(dashboard.subprocess, 'run', return_value=Mock(returncode=0, stdout='scheduled ok', stderr='')) as mrun:
            # Cookie-only without X-Dashboard-Token rejected
            code, _, _ = _invoke_handler(
                hcls_ctrl, 'POST', '/api/restart',
                {'Cookie': 'dash_token=secret-pin', 'Origin': 'http://127.0.0.1:8787', 'Sec-Fetch-Site': 'same-origin'},
            )
            self.assertEqual(code, 403)
            mrun.assert_not_called()

            # Valid X-Dashboard-Token + Origin + Sec-Fetch-Site succeeds
            code, _, body = _invoke_handler(
                hcls_ctrl, 'POST', '/api/restart',
                {'X-Dashboard-Token': 'secret-pin', 'Origin': 'http://127.0.0.1:8787', 'Sec-Fetch-Site': 'same-origin'},
            )
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)['ok'])
            mrun.assert_called_once()

    def test_startup_fail_closed_and_loopback_helper(self):
        self.assertTrue(dashboard._is_loopback_host('127.0.0.1'))
        self.assertTrue(dashboard._is_loopback_host('localhost'))
        self.assertTrue(dashboard._is_loopback_host('::1'))
        self.assertTrue(dashboard._is_loopback_host('[::1]'))
        self.assertFalse(dashboard._is_loopback_host('100.117.216.58'))
        self.assertFalse(dashboard._is_loopback_host('0.0.0.0'))
        self.assertFalse(dashboard._is_loopback_host(''))

        with self.assertRaises(SystemExit):
            dashboard.validate_config('127.0.0.1', allow_control=True, token='')
        with self.assertRaises(SystemExit):
            dashboard.validate_config('100.117.216.58', allow_control=False, token='   ')
        with self.assertRaises(SystemExit):
            dashboard.validate_config('100.117.216.58', allow_control=True, token='')

        # Loopback read-only without token is allowed; tokened non-loopback/control is allowed
        dashboard.validate_config('127.0.0.1', allow_control=False, token='')
        dashboard.validate_config('100.117.216.58', allow_control=True, token='valid-token')

        # main() fail-closed before creating HTTPServer
        with patch.object(sys, 'argv', ['dashboard.py', '--host', '100.117.216.58', '--allow-control']), \
             patch.dict(dashboard.os.environ, {'DASHBOARD_TOKEN': ''}, clear=False), \
             patch.object(dashboard, 'ThreadingHTTPServer') as srv:
            with self.assertRaises(SystemExit):
                dashboard.main()
            srv.assert_not_called()

    def test_host_header_validation_and_csrf_guards(self):
        self._seed_full()
        (self.base / 'ops').mkdir()
        (self.base / 'ops' / 'self_restart.sh').write_text('#!/bin/sh\necho ok\n')
        dd = dashboard.DashboardData(self.base, self.data, 'fake.service', allow_control=True)
        hcls = dashboard.make_handler(dd, auth_token='tok123', bound_host='127.0.0.1')

        # Missing Host or DNS rebinding Host -> 403
        code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview', {'Authorization': 'Bearer tok123'}, default_host=None)
        self.assertEqual(code, 403)
        code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview', {'Host': 'evil.com:8787', 'Authorization': 'Bearer tok123'})
        self.assertEqual(code, 403)
        code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview', {'Host': '127.0.0.1@evil.com', 'Authorization': 'Bearer tok123'})
        self.assertEqual(code, 403)

        # IPv6 loopback [::1]:8787 allowed
        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            code, _, _ = _invoke_handler(hcls, 'GET', '/api/overview', {'Host': '[::1]:8787', 'Authorization': 'Bearer tok123'})
            self.assertEqual(code, 200)

        # Non-loopback bound host rejects localhost, allows bound host & DASHBOARD_ALLOWED_HOSTS
        hcls_ts = dashboard.make_handler(dd, auth_token='tok123', bound_host='100.117.216.58')
        code, _, _ = _invoke_handler(hcls_ts, 'GET', '/api/overview', {'Host': 'localhost:8787', 'Authorization': 'Bearer tok123'})
        self.assertEqual(code, 403)
        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            code, _, _ = _invoke_handler(hcls_ts, 'GET', '/api/overview', {'Host': '100.117.216.58:8787', 'Authorization': 'Bearer tok123'})
            self.assertEqual(code, 200)
            with patch.dict(dashboard.os.environ, {'DASHBOARD_ALLOWED_HOSTS': 'dash.tailnet.ts.net'}):
                code, _, _ = _invoke_handler(hcls_ts, 'GET', '/api/overview', {'Host': 'dash.tailnet.ts.net:8787', 'Authorization': 'Bearer tok123'})
                self.assertEqual(code, 200)

        # CSRF checks on POST /api/login and POST /api/restart
        for bad_hdrs in (
            {'Origin': 'http://evil.com:8787', 'X-Dashboard-Token': 'tok123'},
            {'Origin': 'http://127.0.0.1:9999', 'X-Dashboard-Token': 'tok123'},
            {'Origin': 'null', 'X-Dashboard-Token': 'tok123'},
            {'Sec-Fetch-Site': 'cross-site', 'X-Dashboard-Token': 'tok123'},
            {'Sec-Fetch-Site': 'same-site', 'X-Dashboard-Token': 'tok123'},
        ):
            code, _, _ = _invoke_handler(hcls, 'POST', '/api/login', bad_hdrs)
            self.assertEqual(code, 403, f'login should reject {bad_hdrs}')
            code, _, _ = _invoke_handler(hcls, 'POST', '/api/restart', bad_hdrs)
            self.assertEqual(code, 403, f'restart should reject {bad_hdrs}')

        # Wrong token on login / restart
        code, _, _ = _invoke_handler(hcls, 'POST', '/api/login', body=json.dumps({'token': 'wrong'}))
        self.assertEqual(code, 401)
        code, _, _ = _invoke_handler(hcls, 'POST', '/api/restart', {'X-Dashboard-Token': 'wrong'})
        self.assertEqual(code, 401)

    def test_multiline_pem_and_bot_token_redaction(self):
        pem = (
            '-----BEGIN OPENSSH PRIVATE KEY-----\n'
            'b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n'
            'QyNTUxOQAAACBfakekeymaterial1234567890abcdefghijklmnop\n'
            '-----END OPENSSH PRIVATE KEY-----'
        )
        (self.data / 'relay.log').write_text(
            '2026-01-01 INFO boot\n'
            '2026-01-01 WARN url https://api.telegram.org/bot1234567:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345/getMe\n'
            f'{pem}\n'
            '2026-01-01 INFO done\n'
        )
        dd = dashboard.DashboardData(self.base, self.data, 'fake.service')
        with patch.object(dashboard.subprocess, 'run', side_effect=OSError('no systemd')):
            lg = dd.logs(lines=20)
        joined = '\n'.join(lg['lines'])
        self.assertEqual(lg['source'], 'relay.log')
        self.assertNotIn('1234567:ABCDEFGHIJKLMNOPQRSTUVWXYZ', joined)
        self.assertNotIn('BEGIN OPENSSH PRIVATE KEY', joined)
        self.assertNotIn('b3BlbnNzaC1rZXktdjE', joined)
        self.assertIn('[REDACTED]', joined)

        # Also check journalctl stdout multi-line redaction
        stdout_text = f'INFO ok\n{pem}\nbot7654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345\n'
        with patch.object(dashboard.subprocess, 'run', return_value=Mock(returncode=0, stdout=stdout_text, stderr='')):
            lg_j = dd.logs(lines=20)
        joined_j = '\n'.join(lg_j['lines'])
        self.assertEqual(lg_j['source'], 'journalctl')
        self.assertNotIn('b3BlbnNzaC1rZXktdjE', joined_j)
        self.assertNotIn('7654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ', joined_j)

    def test_assets_reject_symlinks(self):
        outside = self.base / 'outside_secret.txt'
        outside.write_text('TOP_SECRET_OUTSIDE')
        outside_dir = self.base / 'outside_dir'
        outside_dir.mkdir()
        (outside_dir / 'SKILL.md').write_text('OUTSIDE_SKILL_SECRET')

        adir = self.data / 'assets'
        sc_dir = adir / '-2:10:owner-1'
        (sc_dir / 'memories').mkdir(parents=True)
        (sc_dir / 'skills' / 'good-skill').mkdir(parents=True)
        (sc_dir / 'memories' / 'real.md').write_text('safe memory content')
        (sc_dir / 'memories' / 'link.md').symlink_to(outside)
        (sc_dir / 'skills' / 'good-skill' / 'SKILL.md').write_text('safe skill content')
        (sc_dir / 'skills' / 'link-skill').symlink_to(outside_dir)
        (adir / '-2:99:owner-1').symlink_to(outside_dir)

        dd = dashboard.DashboardData(self.base, self.data, 'fake.service')
        mh = dd.memory_and_history()
        self.assertEqual([m['name'] for m in mh['memories']], ['real'])
        self.assertEqual([s['name'] for s in mh['skills']], ['good-skill'])
        all_bodies = ' '.join(x['body'] for x in mh['memories'] + mh['skills'])
        self.assertNotIn('TOP_SECRET_OUTSIDE', all_bodies)
        self.assertNotIn('OUTSIDE_SKILL_SECRET', all_bodies)

    def test_chat_topic_room_lookup_and_no_n_plus_one(self):
        now = time.time()
        (self.data / 'routes.json').write_text(json.dumps({
            'owner_id': 1,
            'allowed_chats': [-2, -3],
            'default': {'engine': 'codex', 'model': 'gpt-5'},
            'rooms': {
                '-2:10': {'name': 'ChatScoped', 'engine': 'agy', 'model': 'gemini-4'},
                '-3:10': {'name': 'OtherChat', 'engine': 'claude', 'model': 'sonnet'},
                '20': {'name': 'TopicOnly', 'engine': 'codex', 'model': 'gpt-5'},
            },
        }))
        with sqlite3.connect(self.data / 'state.db') as db:
            db.executescript("""
                create table sessions(room text, engine text, session_id text, updated real);
                create table kv(k text primary key, v text);
                create table usage(day text, model text, room text, ts real, inputs int, outputs int, account text);
                create table tasks(room text, n int, uid int, state text, mode text);
                create table journal(room text, n int, event text, at real);
            """)
            for idx in range(1, 13):
                rm = f'-2:{100 + idx}:owner-1'
                db.execute("insert into tasks values(?,1,?,'success','auto')", (rm, idx * 10))
                db.execute("insert into tasks values(?,2,?,'running','auto')", (rm, idx * 10 + 1))
                db.execute("insert into journal values(?,1,'running',?)", (rm, now - 20))
                db.execute("insert into journal values(?,1,'success',?)", (rm, now - 10))
                db.execute("insert into journal values(?,2,'running',?)", (rm, now - idx))

        dd = dashboard.DashboardData(self.base, self.data, 'fake.service')
        self.assertEqual(dd.room_label('-2:10:owner-1'), 'ChatScoped (#10)')
        self.assertEqual(dd.room_label('-3:10:owner-1'), 'OtherChat (#10)')
        self.assertEqual(dd.room_label('-2:20:owner-1'), 'TopicOnly (#20)')

        queries = []
        orig_connect = dashboard._ro_connect

        def traced_connect(path):
            con = orig_connect(path)
            if con is not None:
                con.set_trace_callback(queries.append)
            return con

        with patch.object(dashboard, '_ro_connect', side_effect=traced_connect):
            rm_res = dd.rooms()
            room_queries = len(queries)
            queries.clear()
            tk_res = dd.tasks(limit=24)
            task_queries = len(queries)

        self.assertTrue(any(r['scope'] == '-2:10:owner-1' and r['label'] == 'ChatScoped (#10)' and r['engine'] == 'agy' for r in rm_res['rooms']))
        self.assertTrue(any(r['scope'] == '-3:10:owner-1' and r['label'] == 'OtherChat (#10)' and r['engine'] == 'claude' for r in rm_res['rooms']))
        self.assertFalse(any(r['topic'] == '-2:10' for r in rm_res['rooms']))
        self.assertEqual(len(tk_res['tasks']), 24)
        # Constant batched query counts (rooms: 6 queries vs 4+2*12=28; tasks: 2 queries vs 1+24=25)
        self.assertLessEqual(room_queries, 7)
        self.assertLessEqual(task_queries, 3)


if __name__ == '__main__':
    unittest.main()
