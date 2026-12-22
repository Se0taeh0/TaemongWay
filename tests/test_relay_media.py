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
