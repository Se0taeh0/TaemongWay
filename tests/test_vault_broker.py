import _paths
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import adapters
import broker
import vault_store
from test_phase1 import r, cli, root
from test_phase2 import Telegram


class VaultAndBrokerTests(unittest.TestCase):
    def test_vault_store_keyring_fallback_otp_and_multi_origin(self):
        ring = {}
        keyring_locked = {'flag': False}

        def fake_secret_tool(cmd, input='', **kw):
            op = cmd[1]
            h = cmd[-1]
            if op == 'store':
                ring[h] = input
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if op == 'lookup':
                if keyring_locked['flag'] or h not in ring:
                    return subprocess.CompletedProcess(cmd, 1, '', 'locked')
                return subprocess.CompletedProcess(cmd, 0, ring[h], '')
            if op == 'clear':
                ring.pop(h, None)
                return subprocess.CompletedProcess(cmd, 0, '', '')
            raise AssertionError(op)

        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            vault_store.add_item(
                data, 'github', 'https://github.com/login', 'me@example.com', 'S3cr3tPass!',
                note='dev', otp_secret='JBSWY3DPEHPK3PXP', run_fn=fake_secret_tool,
            )
            raw_index = (data / 'vault_index.json').read_text(encoding='utf-8')
            self.assertNotIn('S3cr3tPass!', raw_index)
            self.assertNotIn('JBSWY3DPEHPK3PXP', raw_index)

            vault_store.add_origin(data, 'github', 'https://auth.github.com')
            items = vault_store.list_items(data)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]['origins'], ['https://github.com', 'https://auth.github.com'])
            self.assertTrue(items[0]['has_otp'])
            self.assertNotIn('password', items[0])
            self.assertNotIn('otp_secret', items[0])

            # Simulate headless reboot where GNOME Keyring is locked -> encrypted fallback must still resolve
            keyring_locked['flag'] = True
            resolved = vault_store.resolve_secret(data, 'github', run_fn=fake_secret_tool)
            self.assertEqual(resolved['password'], 'S3cr3tPass!')
            self.assertEqual(len(vault_store.totp_now(resolved['otp_secret'], at=59)), 6)

            # Update password while keyring is locked -> later when keyring unlocks with OLD password, must still return NEW password
            def locked_store(cmd, input='', **kw):
                if cmd[1] == 'store':
                    return subprocess.CompletedProcess(cmd, 1, '', 'keyring locked')
                return fake_secret_tool(cmd, input=input, **kw)
            vault_store.add_item(data, 'github', 'https://github.com/login', 'me@example.com', 'BrandNewPass99!', run_fn=locked_store)
            keyring_locked['flag'] = False  # Old 'S3cr3tPass!' is still in ring!
            self.assertEqual(vault_store.resolve_secret(data, 'github', run_fn=fake_secret_tool)['password'], 'BrandNewPass99!')

            self.assertTrue(vault_store.remove_item(data, 'github', run_fn=fake_secret_tool))
            self.assertEqual(vault_store.list_items(data), [])
            with self.assertRaises(PermissionError):
                vault_store.resolve_secret(data, 'github', run_fn=fake_secret_tool)

    def test_import_hermes_vault_blind_transfer(self):
        from cryptography.fernet import Fernet

        ring = {}
        def fake_secret_tool(cmd, input='', **kw):
            if cmd[1] == 'store':
                ring[cmd[-1]] = input
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd[1] == 'lookup':
                return subprocess.CompletedProcess(cmd, 0 if cmd[-1] in ring else 1, ring.get(cmd[-1], ''), '')
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with tempfile.TemporaryDirectory() as td:
            hv = Path(td) / 'hermes_vault'
            hv.mkdir()
            key = Fernet.generate_key()
            (hv / 'vault.key').write_bytes(key)
            payload = {
                'version': 1,
                'items': [
                    {
                        'kind': 'login',
                        'label': 'Sample Portal',
                        'origin': 'https://portal.example.org',
                        'identifier': 'user01',
                        'secret': {'password': 'pw-sample-123'},
                    },
                    {
                        'kind': 'payment',
                        'label': 'card',
                        'secret': {'card_number': '1111'},
                    },
                ],
            }
            (hv / 'vault.json.enc').write_bytes(Fernet(key).encrypt(json.dumps(payload).encode()))
            dest = Path(td) / 'taemong_data'
            res = vault_store.import_hermes_vault(dest, hv, run_fn=fake_secret_tool)
            self.assertEqual(len(res['imported']), 1)
            self.assertEqual(res['imported'][0]['handle'], 'sample-portal')
            self.assertEqual(len(res['skipped']), 1)
            # Re-importing must be idempotent (no duplicate handle)
            res2 = vault_store.import_hermes_vault(dest, hv, run_fn=fake_secret_tool)
            self.assertEqual(res2['imported'][0]['handle'], 'sample-portal')
            self.assertEqual(len(vault_store.list_items(dest)), 1)
            self.assertNotIn('pw-sample-123', (dest / 'vault_index.json').read_text(encoding='utf-8'))
            self.assertEqual(vault_store.resolve_secret(dest, 'sample-portal', run_fn=fake_secret_tool)['password'], 'pw-sample-123')

    def test_guard_blocks_vault_files_browser_profile_and_keyring(self):
        for bad_cmd in (
            'secret-tool lookup service taemong-vault handle github',
            'taemong-vault list',
            'cat data/vault_index.json',
            'cat data/vault.enc',
            'cat data/vault.key',
            'ls data/browser-profile/Default',
            'python3 -c "import dbus; org.freedesktop.secrets"',
        ):
            p = cli('core/guard.py', str(root / 'missing'), '-2:601',
                    stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': bad_cmd}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'], 'deny', bad_cmd)
        for bad_file in ('data/vault_index.json', 'data/vault.enc', 'data/vault.key', 'data/browser.json', 'data/browser-profile/Default/Cookies'):
            p = cli('core/guard.py', str(root / 'missing'), '-2:601', str(root),
                    stdin=json.dumps({'tool_name': 'Read', 'tool_input': {'file_path': bad_file}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'], 'deny', bad_file)

    def test_broker_vault_fill_structured_reasons_iframe_and_2step(self):
        class FakeFrame:
            def __init__(self, url, result):
                self.url = url
                self.result = result
                self.eval_args = None
            def evaluate(self, script, arg=None):
                self.eval_args = arg
                return self.result

        class FakePage:
            def __init__(self, url, result, frames=None):
                self.url = url
                self.result = result
                self.frames = frames or [self]
                self.eval_args = None
            def bring_to_front(self): pass
            def title(self): return 'Login Page'
            def evaluate(self, script, arg=None):
                self.eval_args = arg
                return self.result

        with tempfile.TemporaryDirectory() as td:
            v = broker.Viewer(None, {'__free__': {'allow_free': True}}, data_dir=td)
            v.page = FakePage('https://github.com/login', {'ok': True, 'stage': 'username_only', 'message': '1단계 아이디 입력 완료'})
            sec = {'origin': 'https://github.com', 'origins': ['https://github.com'], 'username': 'u', 'password': 'pw!', 'otp_secret': ''}
            with patch.object(vault_store, 'list_items', return_value=[{'handle': 'github', 'origin': 'https://github.com', 'origins': ['https://github.com'], 'username': 'u', 'has_otp': False, 'note': ''}]), \
                 patch.object(vault_store, 'resolve_secret', return_value=sec):
                self.assertEqual(v.act('vault_list')['items'][0]['handle'], 'github')
                self.assertEqual(v.act('page_info')['title'], 'Login Page')
                r1 = v.act('vault_fill', 'github', 'https://free.invalid', 'github')
                self.assertTrue(r1['ok'])
                self.assertEqual(r1['stage'], 'username_only')

                # Same-origin iframe fallback when top document has no form
                child = FakeFrame('https://github.com/embed/login', {'ok': True, 'stage': 'login', 'message': '아이디·비밀번호 입력 완료'})
                v.page = FakePage('https://github.com/portal', {'ok': False, 'reason': '입력칸 없음'}, frames=[None, child])
                v.page.frames[0] = v.page
                r2 = v.act('vault_fill', 'github', 'https://free.invalid', 'github')
                self.assertTrue(r2['ok'])
                self.assertEqual(child.eval_args[0], ['https://github.com'])

                # Origin mismatch returns structured reason (never executes JS)
                v.page = FakePage('https://evil-phish.example/login', {'ok': True})
                r3 = v.act('vault_fill', 'github', 'https://free.invalid', 'github')
                self.assertFalse(r3['ok'])
                self.assertIn('주소 불일치', r3['reason'])
                self.assertIsNone(v.page.eval_args)

    def test_vault_owner_only_and_never_always_allowed(self):
        t = Telegram()
        with patch.object(vault_store, 'list_items', return_value=[{'handle': 'gh', 'origin': 'https://github.com', 'origins': ['https://github.com'], 'username': 'me', 'has_otp': False, 'note': ''}]):
            self.assertTrue(r.command(t, f'{r.OWNER}:0', '/vault list'))
            self.assertIn('https://github.com', t.events[-1][1]['text'])

            # Owner turn works
            out = r.run_tool_step(t, '-2:602', None, {'relay_tool': 'vault_list'})
            self.assertIn('"gh"', out)
            self.assertNotIn('password', out)

            # Non-owner granted full permission MUST still be blocked from vault AND browser tools
            for tool_obj in (
                {'relay_tool': 'vault_list'},
                {'relay_tool': 'web_vault', 'name': 'gh'},
                {'relay_tool': 'web_info'},
                {'relay_tool': 'web_free', 'query': 'https://github.com'},
                {'relay_tool': 'web_shot', 'name': '__free__'},
            ):
                with self.assertRaises(PermissionError):
                    r.run_tool_step(t, '-2:602', None, tool_obj, route={'_grant_level': 3})

        # web_vault must pass allow_always=False and report structured broker message
        with patch.dict(r.CONF, allow_external=True, browser_sites={'__free__': {'allow_free': True}}), \
             patch.object(r, 'confirm', return_value=True) as conf_m, \
             patch.object(adapters, 'browser_data', return_value={'ok': True, 'stage': 'login', 'message': '아이디·비밀번호 입력 완료'}) as bd:
            out2 = r.run_tool_step(t, '-2:602', None, {'relay_tool': 'web_vault', 'name': 'gh'})
            self.assertIn('완료', out2)
            self.assertIn('아이디·비밀번호 입력 완료', out2)
            conf_m.assert_called_once()
            self.assertIs(conf_m.call_args.kwargs.get('allow_always'), False)
            bd.assert_called_once()

        # confirm(allow_always=False) must NOT show '항상 허용' and must NOT auto-approve even if '브라우저' is in always_allow
        r.kv_set('always_allow', json.dumps(['브라우저', '도구:브라우저:클릭']))
        try:
            old_wait = r.WAIT
            r.WAIT = 0.05
            try:
                ok = r.confirm(t, f'{r.OWNER}:0', '브라우저 금고 입력 [gh]', allow_always=False)
                self.assertFalse(ok)
                sent_msg = [e[1] for e in t.events if e[0] == 'sendMessage'][-1]
                labels = [b['text'] for b in sent_msg['reply_markup']['inline_keyboard'][0]]
                self.assertEqual(labels, ['승인', '거부'])
            finally:
                r.WAIT = old_wait
        finally:
            r.kv_set('always_allow', '[]')

    def test_persistent_ssrf_guard_vnc_adoption_and_remask(self):
        class FakeRoute:
            def __init__(self, url):
                self.request = type('Req', (), {'url': url})()
                self.status = None
            def abort(self): self.status = 'abort'
            def continue_(self): self.status = 'continue'

        class FakePage:
            def __init__(self, url):
                self.url = url
                self.frames = []
                self.evals = []
            def is_closed(self): return False
            def bring_to_front(self): pass
            def title(self): return 'VNC Manual Tab'
            def inner_text(self, sel): return 'hello'
            def screenshot(self, **kw): return b'jpg'
            def evaluate(self, script, arg=None):
                self.evals.append(script)
                return True

        class FakePersistentCtx:
            def __init__(self, pages):
                self.pages = pages
                self.route_cb = None
            def route(self, pat, cb):
                self.route_cb = cb

        p1 = FakePage('https://github.com/login')
        p2 = FakePage('https://accounts.kakao.com/login')
        ctx = FakePersistentCtx([p1, p2])
        with tempfile.TemporaryDirectory() as td:
            v = broker.Viewer(None, {'__free__': {'allow_free': True}}, data_dir=td, persistent_ctx=ctx)
            # SSRF guard registered immediately on init
            self.assertIsNotNone(ctx.route_cb)
            for bad_u in ('http://127.0.0.1:8765/', 'http://localhost/admin', 'http://169.254.169.254/latest'):
                rt = FakeRoute(bad_u)
                ctx.route_cb(rt)
                self.assertEqual(rt.status, 'abort', bad_u)
            ok_rt = FakeRoute('https://example.com/app.js')
            ctx.route_cb(ok_rt)
            self.assertEqual(ok_rt.status, 'continue')

            # Without calling open(), adopts active VNC tab p2 and survives popup tab p1
            self.assertEqual(v.act('page_info')['url'], 'https://accounts.kakao.com/login')
            self.assertEqual(v.act('read', '__free__', 'https://free.invalid'), 'hello')
            self.assertIn('data-taemong-vault', p2.evals[-1])
            shot = v.act('screenshot', '__free__', 'https://free.invalid')
            self.assertIn('image_b64', shot)

