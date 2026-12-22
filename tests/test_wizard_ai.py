import _paths
import contextlib
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import wizard_ai as ai


class TestAI(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.out))
        self.which = self.stack.enter_context(patch("wizard_ai.shutil.which"))
        self.run = self.stack.enter_context(patch("wizard_ai.subprocess.run"))
        self.read = self.stack.enter_context(patch("builtins.input"))
        self.env = self.stack.enter_context(patch.dict("os.environ", {"DUMMY_SECRET": "hidden"}))

    def test_claude_recheck(self):
        self.which.side_effect = lambda engine, path: engine == "claude"
        self.run.side_effect = [subprocess.CompletedProcess([], 0, '{"loggedIn":false}', "private"),
                                subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "private")]
        self.read.side_effect = ["", "", "2"]
        selected, choices = ai.choose(Path("/fake path"), "/bin")
        self.assertEqual(selected, {"engine": "claude", "model": "opus"})
        self.assertEqual(choices, [selected])
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/fake path/login/A")
        self.assertNotIn("DUMMY_SECRET", env)
        self.assertNotIn("private", self.out.getvalue())

    def test_codex_models(self):
        self.read.side_effect = ["bad", "", "9", ""]
        self.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(ai.model_catalog, "_load_codex_catalog", return_value=[
            {"model": "hidden", "visibility": "hide"}, {"model": "safe-model"},
            {"model": "bad\nmodel"}]):
            selected, _ = ai.choose(Path("/fake"), "/bin")
        self.assertEqual(selected["model"], "safe-model")
        self.assertNotIn("hidden", self.out.getvalue())

    def test_switch_engine(self):
        self.read.side_effect = ["", "b", "2", "custom"]
        self.run.side_effect = [subprocess.TimeoutExpired([], 8), subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "")]
        selected, _ = ai.choose(Path("/fake"), "/bin", {"engine": "agy", "model": "old"})
        self.assertEqual(self.run.call_args_list[0].args[0], ["agy", "login", "--status"])
        self.assertEqual(selected, {"engine": "claude", "model": "custom"})

    def test_agy_negative(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "not signed in", "")
        self.assertFalse(ai.signed_in("agy", {}))

    def test_missing(self):
        self.which.return_value = None
        with self.assertRaises(ValueError):
            ai.choose(Path("/fake"), "/bin")
        self.run.assert_not_called()

    def test_inline_login(self):
        self.read.side_effect = ["2", "y", ""]
        self.run.side_effect = [subprocess.CompletedProcess([], 1, "", ""), subprocess.CompletedProcess([], 0),
                                subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "")]
        ai.choose(Path("/fake"), "/bin")
        login = self.run.call_args_list[1]
        self.assertEqual(login.args[0], ["claude", "auth", "login"])
        self.assertNotIn("capture_output", login.kwargs)
        self.assertNotIn("DUMMY_SECRET", login.kwargs["env"])
        self.assertEqual(login.kwargs["env"]["CLAUDE_CONFIG_DIR"], "/fake/login/A")

    def test_multi_add_edit_remove(self):
        self.read.side_effect = ["2,2", "2,1", "opus", "custom", "", "", "", "1", ""]
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "")
        with patch.object(ai.model_catalog, "_load_codex_catalog", return_value=[]):
            selected, choices = ai.choose(Path("/fake"), "/bin")
            self.assertEqual(selected["engine"], "claude")
            self.assertEqual(len(choices), 2)
            cfg = {"default": selected, "choices": choices}
            self.assertEqual(ai.choose(Path("/fake"), "/bin", cfg), (selected, choices))
            edited, remaining = ai.choose(Path("/fake"), "/bin", cfg)
            self.assertEqual(edited, choices[1])
            self.assertEqual(remaining, [edited])
            self.assertEqual(len(cfg["choices"]), 2)

    def test_back(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "")
        for answers in (["b"], ["2", "b", "b"]):
            self.read.side_effect = answers
            with self.assertRaises(ai.Back):
                ai.choose(Path("/fake"), "/bin")

    def test_status(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "private")
        cfg = {"default": {"engine": "claude"}, "choices": [{"engine": "claude"}, {"engine": "codex"}]}
        self.assertTrue(ai.status(Path("/fake"), "/bin", cfg))
        self.assertEqual(self.run.call_count, 2)
        self.which.side_effect = lambda cmd, path: cmd == "codex"
        self.assertFalse(ai.status(Path("/fake"), "/bin", cfg))
        self.assertEqual(self.run.call_count, 3)
        self.assertNotIn("private", self.out.getvalue())
