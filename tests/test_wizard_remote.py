import _paths
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import wizard_remote as remote


class RemoteWizardTests(unittest.TestCase):
    def test_validate_target(self):
        t = remote.validate_target('123.45.67.89', 'ubuntu', '22', '')
        self.assertEqual(t, {'host': '123.45.67.89', 'user': 'ubuntu', 'port': 22, 'key_path': ''})
        for bad_host in ('', '-oProxyCommand=bad', 'host name', 'a;rm -rf /'):
            with self.assertRaises(ValueError):
                remote.validate_target(bad_host)
        for bad_user in ('', '-root', 'user name'):
            with self.assertRaises(ValueError):
                remote.validate_target('1.2.3.4', bad_user)
        for bad_port in ('0', '70000', 'abc'):
            with self.assertRaises(ValueError):
                remote.validate_target('1.2.3.4', 'ubuntu', bad_port)
        with self.assertRaises(ValueError):
            remote.validate_target('1.2.3.4', 'ubuntu', 22, '/nonexistent/key.pem')

    def test_ssh_args_with_key(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            kp = f.name
        self.addCleanup(lambda: os.path.exists(kp) and os.unlink(kp))
        with patch.object(remote, 'ssh_binary', return_value='/usr/bin/ssh'):
            argv = remote.ssh_args({'host': '10.0.0.5', 'user': 'ubuntu', 'port': 2222, 'key_path': kp})
        self.assertEqual(argv[0], '/usr/bin/ssh')
        self.assertIn('-i', argv)
        self.assertIn(kp, argv)
        self.assertIn('2222', argv)
        self.assertEqual(argv[-1], 'ubuntu@10.0.0.5')

    def test_probe_and_bootstrap(self):
        target = {'host': '1.2.3.4', 'user': 'ubuntu', 'port': 22, 'key_path': ''}
        responses = [
            (0, 'TAEMONG_PROBE_OK\nOS=Ubuntu 24.04 LTS\nAPT=yes\nPY=yes\nHOME=/home/ubuntu'),
            (0, 'PKGS_OK'),
            (0, 'REMOTE_SCRIPT=/home/ubuntu/TaemongWay/setup_wizard/wizard_windows.py'),
            (0, 'VENV_DONE'),
            (0, 'PW_DONE'),
            (0, 'LINGER_DONE'),
        ]
        seen = []
        with patch.object(remote, 'run_remote', side_effect=responses):
            script = remote.bootstrap_server(target, on_step=lambda i, m: seen.append((i, m)))
        self.assertEqual(script, '/home/ubuntu/TaemongWay/setup_wizard/wizard_windows.py')
        self.assertEqual([i for i, _ in seen], [1, 2, 3, 4, 4, 4])

    def test_unprotected_key_auto_repair_and_retry(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            kp = f.name
        self.addCleanup(lambda: os.path.exists(kp) and os.unlink(kp))
        os.chmod(kp, 0o644)
        calls = []
        def fake_run(args, **kw):
            calls.append(args)
            if len(calls) == 1:
                return MagicMock(returncode=255, stdout=b'', stderr=b'WARNING: UNPROTECTED PRIVATE KEY FILE!')
            return MagicMock(returncode=0, stdout=b'OK', stderr=b'')
        with patch.object(remote, 'ssh_binary', return_value='/usr/bin/ssh'), \
             patch.object(remote.subprocess, 'run', side_effect=fake_run):
            code, out = remote.run_remote({'host': '1.2.3.4', 'user': 'ubuntu', 'port': 22, 'key_path': kp}, 'echo hi')
        self.assertEqual(code, 0)
        self.assertEqual(out, 'OK')
        self.assertEqual(len(calls), 2)
        self.assertEqual(os.stat(kp).st_mode & 0o777, 0o600)

    def test_friendly_errors(self):
        self.assertIn('접속 키', remote._friendly_ssh_error('Permission denied (publickey).', ''))
        self.assertIn('권한', remote._friendly_ssh_error('UNPROTECTED PRIVATE KEY FILE!', 'k.pem'))
        self.assertIn('방화벽', remote._friendly_ssh_error('Connection timed out', ''))

    def test_remote_bridge_protocol(self):
        target = {'host': '1.2.3.4', 'user': 'ubuntu', 'port': 22, 'key_path': ''}
        bridge = remote.RemoteBridge(target, '/home/ubuntu/TaemongWay/setup_wizard/wizard_windows.py')
        fake_proc = MagicMock()
        fake_proc.__enter__.return_value = fake_proc
        fake_proc.stdin = MagicMock()
        fake_proc.stdout = [
            b'Welcome to Ubuntu 24.04 LTS (banner noise)\n',
            b'\n',
            json.dumps(['step', [1, 'AI 선택과 로그인']]).encode() + b'\n',
            json.dumps(['done', 'ok']).encode() + b'\n',
        ]
        with patch.object(remote, 'ssh_binary', return_value='/usr/bin/ssh'), \
             patch.object(remote.subprocess, 'Popen', return_value=fake_proc):
            bridge.run()
        events = []
        while not bridge.events.empty():
            events.append(bridge.events.get_nowait())
        self.assertEqual(events, [('step', [1, 'AI 선택과 로그인']), ('done', 'ok')])

    def test_windows_autostart_vbs(self):
        import windows_setup
        with tempfile.TemporaryDirectory() as td:
            startup = Path(td) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup'
            startup.mkdir(parents=True)
            with patch.object(windows_setup.sys, 'platform', 'win32'), \
                 patch.dict(os.environ, {'APPDATA': td}):
                self.assertTrue(windows_setup.install_windows_autostart('Ubuntu-24.04'))
                self.assertFalse(windows_setup.install_windows_autostart('bad;distro'))
            vbs = startup / 'TaemongWay-Autostart.vbs'
            self.assertTrue(vbs.is_file())
            self.assertIn('wsl.exe -d Ubuntu-24.04 -- true', vbs.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
