import _paths
import base64
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from relay_media import prepare, _check
from store import SECRET


class MediaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'work'
        self.root.mkdir()

    def test_owner_roots_and_sensitive_alias(self):
        from relay_media import prepare_partial

        home = self.root.parent / 'home'
        workdir = self.root.parent / 'project'
        home.mkdir()
        workdir.mkdir()
        home_file = home / 'home.pdf'
        work_file = workdir / 'project.pdf'
        for path in (home_file, work_file):
            path.write_bytes(b'%PDF-1.4\nfixture\n')
        blocked = home / '.ssh' / 'alias.pdf'
        blocked.parent.mkdir()
        blocked.symlink_to(home_file)
        links = f'MEDIA:{home_file}\nMEDIA:{work_file}\nMEDIA:{blocked}'
        errors = []
        _, paths = prepare_partial(links, self.root, SECRET, extra_roots=(workdir, home),
                                   owner_mode=True, failures=errors)
        self.assertEqual(paths, [str(home_file), str(work_file)])
        self.assertEqual(errors, ['보안 경로 차단'])
        with self.assertRaises(PermissionError):
            prepare(f'MEDIA:{home_file}', self.root, SECRET)

    def test_owner_any_nonsecret_path_and_strict_secret_block(self):
        from relay_media import prepare_partial
        home = self.root.parent / 'home'
        export = self.root.parent / 'external_export'
        codex_img = home / '.codex' / 'generated_images' / 'abc' / 'out.png'
        codex_img.parent.mkdir(parents=True)
        export.mkdir(parents=True)
        raw = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
        codex_img.write_bytes(raw)
        pdf = export / '샘플 보고서.pdf'
        pdf.write_bytes(b'%PDF-1.4\nfixture\n')
        dot_ok = home / '.gitignore'
        dot_ok.write_text('*.pyc\n')

        # Owner can attach non-secret files anywhere (hidden dir, external export dir, spaces in name)
        errors = []
        clean, paths = prepare_partial(
            f'MEDIA:{codex_img}\n[문서](sandbox:{pdf})\nMEDIA:{dot_ok}',
            self.root, SECRET, extra_roots=(), owner_mode=True, failures=errors,
        )
        self.assertEqual(errors, [])
        self.assertEqual(paths, [str(codex_img.resolve()), str(pdf.resolve()), str(dot_ok.resolve())])

        # Non-owner is strictly confined to room workspace
        g_err = []
        _, g_paths = prepare_partial(
            f'MEDIA:{codex_img}\nMEDIA:{pdf}',
            self.root, SECRET, extra_roots=(), owner_mode=False, failures=g_err,
        )
        self.assertEqual(g_paths, [])
        self.assertEqual(len(g_err), 2)

        # Real secrets remain strictly blocked even in owner mode
        codex_auth = home / '.codex' / 'auth.json'
        codex_auth.write_text('{"token":"x"}')
        claude_cred = home / '.claude' / '.credentials.json'
        claude_cred.parent.mkdir(parents=True)
        claude_cred.write_text('{}')
        ssh_key = home / '.ssh' / 'id_ed25519'
        ssh_key.parent.mkdir(parents=True)
        ssh_key.write_text('key')
        for secret_file in (codex_auth, claude_cred, ssh_key):
            s_err = []
            c_s, p_s = prepare_partial(f'MEDIA:{secret_file}', self.root, SECRET, owner_mode=True, failures=s_err)
            self.assertEqual(p_s, [], secret_file)
            self.assertEqual(s_err, ['보안 경로 차단'], secret_file)
            self.assertIn('보안 경로 차단', c_s)

    def test_links(self):
        p = self.root / 'a.png'
        p.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
        # Offline test suites install process-wide audit hooks blocking /usr/bin/file.
        # Stub only the MIME probe while exercising both real attachment paths.
        with patch('relay_media.subprocess', wraps=subprocess) as probe:
            probe.run.return_value = subprocess.CompletedProcess([], 0, stdout=b'image/png\n')
            self.assertEqual(prepare(f'사진\nMEDIA:a.png\n![화면](sandbox:{p})', self.root, SECRET),
                             ('사진', [str(p)]))
            probe.run.assert_called_with(['/usr/bin/file', '-b', '--mime-type', '-'],
                                         input=p.read_bytes(), capture_output=True, check=True, timeout=4)

    def test_json_snapshot(self):
        import json
        p = self.root / 'a.json'
        obj = {'items': [{'token': 'fixture', 'name': 'visible'}], 'count': 2}
        p.write_text(json.dumps(obj))
        result = json.loads(_check(p, self.root, SECRET, snapshot=True))
        self.assertEqual(result, {'items': [{'token': '[REDACTED]', 'name': 'visible'}], 'count': 2})
        self.assertEqual(json.loads(p.read_text()), obj)

    def test_block(self):
        p = self.root / 'a.txt'
        p.write_text('x' * 300000 + ' password=example')
        self.assertEqual(prepare('MEDIA:a.txt', self.root, SECRET), ('', [str(p)]))
        self.assertTrue(_check(p,self.root,SECRET,snapshot=True).endswith(b' password=[REDACTED]'))
        self.assertTrue(p.read_bytes().endswith(b'password=example'))
        p.write_text('ok')
        self.assertEqual(prepare('MEDIA:a.txt', self.root, SECRET), ('', [str(p)]))
        (self.root / 'sym.txt').symlink_to(p)
        (self.root / 'fake.jpg').write_text('bad')
        (self.root.parent / 'outside.txt').write_text('ok')
        for name in ['sym.txt', 'fake.jpg', '../outside.txt', 'missing.png', 'a.txt b.txt']:
            with self.assertRaisesRegex(PermissionError, 'unsafe attachment'):
                prepare('MEDIA:' + name, self.root, SECRET)


class DeliveryPathsTest(unittest.TestCase):
    def test_shared_limit_and_priority(self):
        from relay_media import delivery_paths
        self.assertEqual(delivery_paths(list('abcde'), list('fghi')), list('abcde'))
        self.assertEqual(delivery_paths(['a','b'], [Path('a'),'c','d','e','f']), list('abcde'))
