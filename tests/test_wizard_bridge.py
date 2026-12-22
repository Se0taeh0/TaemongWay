"""Offline bridge tests. No real login, bot, or configuration."""
import _paths
import getpass
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import wizard
from wizard_bridge import WizardBridge


class WizardBridgeTest(unittest.TestCase):
    def setUp(self):
        installer = patch("wizard_install.offer")
        installer.start()
        self.addCleanup(installer.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bridge = WizardBridge(self.root, path="")
        self.seen = []
        self.addCleanup(self.stop)

    def stop(self):
        self.bridge.cancel()
        if self.bridge._worker.ident:
            self.bridge._worker.join(2)

    def until(self, kind):
        while True:
            event = self.bridge.events.get(timeout=2)
            self.seen.append(event)
            if event[0] == kind:
                return event[1]
            self.assertNotEqual(event[0], "done", self.seen)

    def test_setup_and_back(self):
        with patch.object(wizard.wizard_ai.shutil, "which", return_value="available"), \
             patch.object(wizard.wizard_ai, "_environment", return_value={}), \
             patch.object(wizard.wizard_ai, "signed_in", return_value=True), \
             patch.object(wizard.wizard_ai, "_models", return_value=["demo"]), \
             patch.object(wizard.wizard_pair, "_request") as network:
            self.assertFalse(self.bridge.answer("early"))
            self.bridge.start()
            self.assertEqual(self.until("step")[0], 1)
            self.assertIn("AI 번호", self.until("input"))
            self.bridge.answer("1")
            self.assertIn("모델 번호", self.until("input"))
            self.bridge.answer("")
            self.assertEqual(self.until("step")[0], 2)
            self.assertIn("BotFather", self.until("secret"))
            self.bridge.answer("dummy-invalid")
            self.until("secret")
            self.bridge.answer("b")
            self.assertEqual(self.until("step")[0], 1)
            self.until("input")
            self.bridge.cancel()
            self.assertEqual(self.until("done"), "cancelled")
            network.assert_not_called()
        self.assertNotIn("dummy-invalid", repr(self.seen))
        self.assertIs(wizard.wizard_pair.getpass, getpass)
        self.assertNotIn("input", vars(wizard))
        self.assertFalse((self.root / "data/routes.json").exists())

    def test_new_session_keeps_isolated_root(self):
        new = self.bridge.new_session()
        self.assertEqual((new.root, new.path), (self.root, ""))
        self.assertIsNot(new.events, self.bridge.events)

    def test_no_engines(self):
        with patch.object(wizard.wizard_ai.shutil, "which", return_value=None):
            self.bridge.start()
            self.assertIn("설치", self.until("error"))
            self.assertEqual(self.until("done"), "error")

    def test_existing_menu(self):
        with patch.object(wizard, "existing", return_value={}):
            self.bridge.start()
            self.assertEqual(self.until("heading"), "태몽 설정")
            self.until("input")
            self.bridge.answer("")
            self.assertEqual(self.until("done"), "ok")

    def test_no_terminal(self):
        def choose_launch(root, path):
            wizard.wizard_start.offer(root)

        with patch("wizard_bridge._terminal", return_value=False), \
             patch.object(wizard, "wizard", side_effect=choose_launch), \
             patch.object(wizard.wizard_start, "run") as run:
            self.bridge.start()
            self.until("input")
            self.bridge.answer("1")
            self.until("input")
            self.bridge.answer("3")
            self.assertEqual(self.until("done"), "ok")
            run.assert_not_called()
