import _paths
import contextlib
import fcntl
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import wizard_start as start


class StartupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'a "$b%"'
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700, parents=True)
        self.token = "123:" + "x" * 35
        self.env = self.data / "relay.env"
        self.env.write_text("RELAY_ACCOUNT_LABEL=A\nTELEGRAM_BOT_TOKEN=" + self.token +
                            "\nLD_PRELOAD=danger\n")
        self.env.chmod(0o600)
        routes = self.data / "routes.json"
        routes.touch(mode=0o600)
        self.unit = self.root / "systemd/user" / start.UNIT
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root)}, clear=True))
        self.out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.ctl = stack.enter_context(patch.object(start, "_ctl"))
        self.execve = stack.enter_context(patch.object(os, "execve"))
        stack.enter_context(patch.object(os, "chdir"))

    def test_later(self):
        with patch("builtins.input", side_effect=["x", ""]):
            start.offer(self.root)
        self.ctl.assert_not_called()
        self.execve.assert_not_called()
        self.assertIn("wizard.py start", self.out.getvalue())

    def test_foreground(self):
        with patch("builtins.input", return_value="1"):
            start.offer(self.root)
        _, argv, env = self.execve.call_args.args
        self.assertEqual(env["TELEGRAM_BOT_TOKEN"], self.token)
        self.assertEqual(env["RELAY_ACCOUNT_LABEL"], "A")
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotIn(self.token, self.out.getvalue() + str(argv))
        self.ctl.assert_not_called()

    def test_private_only(self):
        self.env.chmod(0o644)
        with self.assertRaises(ValueError):
            start.run(self.root)
        self.execve.assert_not_called()

    def test_active(self):
        with (self.data / "poll.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(ValueError):
                start.run(self.root)
        self.execve.assert_not_called()

    def _mock_service(self, existing=False):
        if existing:
            self.unit.parent.mkdir(parents=True)
            self.unit.write_text(start._unit(self.root))
        self.props = dict(LoadState="loaded" if existing else "not-found", ActiveState="inactive",
                          FragmentPath=str(self.unit), DropInPaths="", UnitFileState="disabled")
        def ctl(*args, user=True):
            if not user:
                return "not-found"
            if args[0] == "show":
                return self.props[args[1].partition("=")[2]]
            if args[0] == "start":
                self.props["ActiveState"] = "active"
            if args[0] == "disable":
                self.props["UnitFileState"] = "disabled"
            return ""
        self.ctl.side_effect = ctl

    def test_autostart(self):
        self._mock_service()
        with patch("builtins.input", return_value="2"), \
                patch.object(start, "_polling", side_effect=[False, False, True]), \
                patch.object(start, "_socket_id", side_effect=[None, (1, 2)]):
            start.offer(self.root)
        text = self.unit.read_text()
        self.assertNotIn(self.token, text + self.out.getvalue())
        self.assertIn("$$b%%", text)
        self.assertIn('wizard.py" start', text)
        self.ctl.assert_any_call("start", start.UNIT)
        self.ctl.assert_any_call("enable", start.UNIT)
        self.ctl.assert_called_with("is-enabled", "--quiet", start.UNIT)

    def test_unrelated_unit(self):
        self._mock_service(True)
        self.unit.write_text("original")
        with self.assertRaises(ValueError):
            start._install(self.root)
        with patch("builtins.input", side_effect=AssertionError):
            start.disable(self.root)
        self.assertEqual(self.unit.read_text(), "original")
        self.assertFalse(any(c.args[0] == "disable" for c in self.ctl.call_args_list))

    def test_dropin(self):
        self._mock_service(True)
        self.props["DropInPaths"] = "custom.conf"
        with self.assertRaises(ValueError):
            start._install(self.root)

    def test_retry(self):
        self._mock_service(True)
        before = self.unit.stat().st_ino
        with patch.object(start, "_wait_ready", side_effect=[ValueError("timeout"), None]), \
                patch("builtins.input", side_effect=["2", "y"]):
            start.offer(self.root)
        self.assertEqual(before, self.unit.stat().st_ino)
        self.assertEqual([c.args[0] for c in self.ctl.call_args_list
                          if c.args[0] in {"start", "enable", "stop"}], ["start", "enable"])

    def test_stale_socket(self):
        self._mock_service(True)
        with patch.object(start, "_socket_id", return_value=(1, 2)), \
                patch.object(start.time, "monotonic", side_effect=[0, 21]):
            with self.assertRaises(ValueError):
                start._install(self.root)
        self.assertFalse(any(c.args[0] == "enable" for c in self.ctl.call_args_list))

    def test_disable(self):
        self._mock_service(True)
        self.props["UnitFileState"] = "enabled"
        with patch("builtins.input", side_effect=["", "y"]):
            start.disable(self.root)
            self.assertEqual(self.props["UnitFileState"], "enabled")
            start.disable(self.root)
        self.assertEqual(self.props["UnitFileState"], "disabled")
        self.ctl.assert_any_call("disable", start.UNIT)
        self.assertFalse(any(c.args[0] == "stop" for c in self.ctl.call_args_list))

    def test_status(self):
        self._mock_service(True)
        start.status(self.root)
        self.assertIn("disabled", self.out.getvalue())
        self.assertNotIn(self.token, self.out.getvalue())

    def test_systemd_unavailable(self):
        self.ctl.side_effect = subprocess.CalledProcessError(1, self.token)
        with patch("builtins.input", return_value="2"):
            start.offer(self.root)
        self.assertNotIn(self.token, self.out.getvalue())
        self.assertFalse(self.unit.exists())
        self.assertIn("wizard.py start", self.out.getvalue())
