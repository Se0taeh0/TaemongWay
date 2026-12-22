import _paths
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from wizard_windows import command


class WindowsClient(unittest.TestCase):
    def test_unc(self):
        for host in ('wsl.localhost', 'wsl$'):
            args = command(rf'\\{host}\Ubuntu\home\demo\my project\wizard_windows.py')
            self.assertEqual(args[2], 'Ubuntu')
            self.assertEqual(args[-2], '/home/demo/my project/wizard_windows.py')
        for path in (r'C:\temp\wizard_windows.py',r'\\files\share\x.py'):
            with self.assertRaises(ValueError):
                command(path)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux worker')
    def test_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for folder in ('setup_wizard','core'):
                shutil.copytree(_paths.ROOT/folder,root/folder,ignore=shutil.ignore_patterns('__pycache__'))
            cli = root / '.local/bin/codex'
            cli.parent.mkdir(parents=True)
            cli.touch(mode=0o700)
            result = subprocess.run([sys.executable,'-I','-B',str(root/'setup_wizard/wizard_windows.py'),'--worker'],
                                    env=dict(os.environ,HOME=folder),input=b'',capture_output=True,timeout=10)
            self.assertEqual(result.returncode,0)
            self.assertEqual(json.loads(result.stdout.splitlines()[-1]), ['done','cancelled'])
