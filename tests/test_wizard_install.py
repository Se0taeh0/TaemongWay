import _paths
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import wizard_install as wi


class TestInstall(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.out))
        self.which = stack.enter_context(patch("wizard_install.shutil.which"))
        self.run = stack.enter_context(patch("wizard_install.subprocess.run"))
        self.read = stack.enter_context(patch("builtins.input"))
        self.installed = set()
        self.which.side_effect = lambda name, path=None: f"/x/{name}" if name in self.installed | {"curl"} else None

    def test_nothing_missing_no_prompt(self):
        self.installed = {"claude", "codex", "agy"}
        wi.offer("/bin")
        self.read.assert_not_called()

    def test_skip_when_one_installed(self):
        self.installed = {"claude"}
        self.read.side_effect = [""]
        wi.offer("/bin")
        self.run.assert_not_called()

    def test_required_when_none(self):
        def ran(*a, **k):
            self.installed.add("claude")
            return subprocess.CompletedProcess([], 0, "done\n", None)
        self.run.side_effect = ran
        self.read.side_effect = ["", "9", "1", ""]
        wi.offer("/bin")
        cmd = self.run.call_args.args[0]
        self.assertEqual(cmd[:2], ["bash", "-c"])
        self.assertIn("https://claude.ai/install.sh", cmd[2])
        self.assertIn("하나 이상", self.out.getvalue())
        self.assertIn("✓ Claude Code 설치 완료", self.out.getvalue())

    def test_back(self):
        self.read.side_effect = ["b"]
        with self.assertRaises(wi.Back):
            wi.offer("/bin")

    def test_codex_uses_user_prefix(self):
        self.installed = {"node", "npm", "claude", "agy"}
        def ran(cmd, **k):
            self.installed.add("codex")
            return subprocess.CompletedProcess(cmd, 0, "", None)
        self.run.side_effect = ran
        with tempfile.TemporaryDirectory() as home:
            self.assertTrue(wi.install("codex", "/bin", home))
            cmd = self.run.call_args.args[0]
        self.assertEqual(cmd[-4:], ["-g", "--prefix", str(Path(home) / ".local"), "@openai/codex"])
        self.assertNotIn("capture_output", self.run.call_args.kwargs)
        self.assertEqual(self.run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_failure_reported(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, "boom\n", None)
        self.assertFalse(wi.install("agy", "/bin"))
        self.assertIn("antigravity.google/cli/install.sh", self.run.call_args.args[0][2])
        self.assertIn("확인하지 못했어", self.out.getvalue())

    def test_env_drops_secrets(self):
        with patch.dict("os.environ", {"SECRET_TOKEN": "x", "HOME": "/h"}):
            env = wi._env("/bin")
        self.assertNotIn("SECRET_TOKEN", env)
        self.assertEqual(env["PATH"], "/bin")


if __name__ == "__main__":
    unittest.main()
