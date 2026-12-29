import _paths
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import wizard


class WizardTests(unittest.TestCase):
    def setUp(self):
        installer = patch("wizard_install.offer")
        installer.start()
        self.addCleanup(installer.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.token = "12345:" + "x" * 35
        self.output = io.StringIO()
        self.env = self.data / "relay.env"
        self.routes = self.data / "routes.json"

    def setup_bot(self, answers=("y",""), owner=987654, token=None, engine="codex"):
        selected = {"engine": engine, "model": "test-model"}
        with patch("wizard_ai.choose", return_value=(selected, [selected])), \
             patch("wizard_pair.pair", return_value=(owner, token or self.token)), \
             patch("wizard_start.offer") as offer, \
             patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(self.output):
            wizard.wizard(self.root, "")
            return offer.called

    def test_cancel_then_retry(self):
        self.assertFalse(self.setup_bot(("",)))
        self.assertFalse(self.env.exists())
        self.assertFalse(self.routes.exists())
        self.assertTrue(self.setup_bot())

    def test_private(self):
        self.setup_bot()
        self.assertEqual(self.output.getvalue().splitlines()[0], "Welcome to TaemongWay!")
        self.assertNotIn(self.token, self.output.getvalue())
        self.assertNotIn("987654", self.output.getvalue())
        for name, mode in [(".", 0o700), ("login/A", 0o700), ("routes.json", 0o600), ("relay.env", 0o600)]:
            self.assertEqual((self.data / name).stat().st_mode & 0o777, mode)
        config = json.loads(self.routes.read_text())
        self.assertEqual(config["allowed_chats"], [])
        self.assertEqual(config["guest_chat"], 0)
        self.assertIs(config["shared_room_default_work"], True)
        self.assertEqual(config["shared_readonly_roots"], [])
        self.assertEqual(config["compact_after_tokens"], 90000)
        self.assertIs(config["agy_skip_permissions"], True)
        self.assertIs(config["daily_shared_rooms"], True)
        self.assertEqual(config["default"]["engine"], "codex")
        self.assertIn(self.token, self.env.read_text())

    def test_update(self):
        self.setup_bot()
        env = self.env.read_bytes()
        self.setup_bot(("1", "y"), engine="claude")
        self.assertEqual(env, self.env.read_bytes())
        self.assertEqual(json.loads(self.routes.read_text())["default"]["engine"], "claude")
        routes = self.routes.read_bytes()
        with self.assertRaises(ValueError):
            self.setup_bot(("2", "y"), owner=111)
        self.assertEqual(env, self.env.read_bytes())
        self.setup_bot(("2", "y"), token=self.token + "z")
        self.assertIn(self.token + "z", self.env.read_text())
        self.assertEqual(routes, self.routes.read_bytes())
        self.assertTrue(self.setup_bot(("3",)))

    def test_existing_unmanaged(self):
        self.data.mkdir(mode=0o700)
        wizard.publish(self.data, {"routes.json": "{}", "relay.env": "preserve"})
        with self.assertRaises(ValueError):
            self.setup_bot()
        self.assertEqual(self.env.read_text(), "preserve")

    def test_locked(self):
        self.setup_bot()
        with wizard.exclusive(self.data), self.assertRaises(ValueError):
            self.setup_bot(("1",))

    def test_symlink(self):
        self.data.symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.setup_bot()

    def test_relay_offline(self):
        self.setup_bot()
        for path in (*wizard.ROOT.glob("*.py"), *wizard.ROOT.glob("core/*.py"), *wizard.ROOT.glob("setup_wizard/*.py")):
            target = self.root / path.relative_to(wizard.ROOT)
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, target)
        code = """
import sys
sys.path.insert(0, '.')
import relay
from unittest.mock import patch
assert relay.load_token()
assert relay.claude_env()['CLAUDE_CONFIG_DIR'].endswith('/login/A')
assert relay.route_for(relay.OWNER, 0)['engine'] == 'codex'
with patch('shutil.which', side_effect=lambda name, **kw: name if name == 'codex' else None), patch('subprocess.run'):
    assert relay.preflight()['ready']
with patch('shutil.which', return_value=None), patch('subprocess.run'):
    assert not relay.preflight()['ready']
"""
        env = dict(line.split("=", 1) for line in self.env.read_text().splitlines())
        subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=self.root,
                       env=dict(env, HOME=str(self.root), PATH=os.defpath), check=True)

    def test_complete_dialog(self):
        # Keep all prompts, filesystem operations and selection logic real.
        replies = [{"is_bot": True, "username": "demo_bot", "id": 12345}, {"url": ""},
                   [{"update_id": 1, "message": {"chat": {"type": "private", "id": 42},
                     "from": {"id": 42, "is_bot": False}, "text": "AB" * 8}}], []]
        with patch("shutil.which", side_effect=lambda name, **kw: name if name == "claude" else None), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"loggedIn":true}')), \
             patch("wizard_pair._api", side_effect=replies), patch("secrets.token_hex", return_value="ab"*8), \
             patch("getpass.getpass", return_value=self.token), \
             patch("builtins.input", side_effect=["", "", "y", "y", "", "3"]), \
             contextlib.redirect_stdout(self.output):
            wizard.wizard(self.root, "")
        self.assertEqual(json.loads(self.routes.read_text())["owner_id"], 42)
        self.assertIn("python3 setup_wizard/wizard.py start", self.output.getvalue())
        self.assertNotIn(self.token, self.output.getvalue())

    def test_back_and_keep_pairing(self):
        self.assertTrue(self.setup_bot(("b", "b", "", "y", "")))
        self.assertTrue(self.routes.exists())

    def test_management(self):
        self.setup_bot()
        with patch("wizard_start.status") as status, patch("wizard_start.disable") as disable, \
             patch("wizard_pair.check", return_value=True), patch("wizard_ai.status"), \
             patch("wizard_probe.run") as run:
            self.setup_bot(("4", "5", "6", "", ""))
            status.assert_called_once()
            disable.assert_called_once()
            run.assert_not_called()
            self.setup_bot(("6", "y", ""))
            run.assert_called_once_with(self.root)

    @staticmethod
    def probe_update(owner=42, mid=22, marker="probe_hello", sender=42, chat_type="private"):
        return {"update_id": 50, "callback_query": {
            "id": "button", "data": marker, "from": {"id": sender, "is_bot": False},
            "message": {"chat": {"id": owner, "type": chat_type}, "message_id": mid}}}

    def test_model_probe(self):
        from unittest.mock import Mock
        from wizard_probe import probe
        relay = Mock(OWNER="42", CONF={"default": {"engine": "claude", "model": "test"}})
        api = Mock(side_effect=[{"chat": {"id": 42}, "message_id": 22},
                                [self.probe_update()], True, []])
        model = relay.engine_fn.return_value
        with patch("secrets.token_hex", return_value="hello"):
            model.return_value = "untrusted"
            self.assertEqual(probe(relay, api, self.token), 2)
            api.assert_not_called()
            model.return_value = "hello"
            self.assertEqual(probe(relay, api, self.token), 0)
            self.assertEqual([call.args[1] for call in api.call_args_list],
                             ["sendMessage", "getUpdates", "answerCallbackQuery", "getUpdates"])
            self.assertEqual(api.call_args_list[0].kwargs["chat_id"], 42)
            self.assertEqual(api.call_args_list[2].kwargs["callback_query_id"], "button")
            self.assertEqual(api.call_args.kwargs["offset"], 51)
            api.side_effect = ValueError()
            self.assertEqual(probe(relay, api, self.token), 3)

    def test_probe_preserves_unrelated_updates(self):
        from unittest.mock import Mock
        import wizard_probe
        for update in ({"message": {}}, self.probe_update(sender=99), self.probe_update(owner=99),
                       self.probe_update(chat_type="group"), self.probe_update(mid=21),
                       self.probe_update(marker="stale")):
            update["update_id"] = 49
            api = Mock(side_effect=[[update, self.probe_update()], True])
            self.assertTrue(wizard_probe._receive(api, self.token, 42, 22, "probe_hello"))
            self.assertEqual([call.args[1] for call in api.call_args_list],
                             ["getUpdates", "answerCallbackQuery"])
            self.assertNotIn("offset", api.call_args_list[0].kwargs)

    def test_probe_reports_timeout_backlog_and_api_failure(self):
        from unittest.mock import Mock
        import wizard_probe
        relay = Mock(OWNER="42", CONF={"default": {"engine": "claude", "model": "test"}})
        relay.engine_fn.return_value.return_value = "hello"
        sent = {"chat": {"id": 42}, "message_id": 22}
        for result, expected in [([], 4), ([{"message": {}}] * 100, 5), (ValueError(), 6)]:
            api = Mock(side_effect=[sent, result])
            with patch("secrets.token_hex", return_value="hello"), \
                 patch("wizard_probe.time.monotonic", side_effect=[0, 0, 61]):
                self.assertEqual(wizard_probe.probe(relay, api, self.token), expected)
            self.assertEqual([call.args[1] for call in api.call_args_list], ["sendMessage", "getUpdates"])
            self.assertNotIn("offset", api.call_args.kwargs)

    def test_probe_english_outcomes_without_display(self):
        import wizard_probe
        from wizard_en import translate
        outcomes = set()
        for code in range(7):
            with self.subTest(code=code), patch("wizard_probe.subprocess.run") as run, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                run.return_value.returncode = code
                self.assertEqual(wizard_probe.run(self.root), code == 0)
                message = translate(output.getvalue().strip())
                self.assertRegex(message, "[A-Za-z]")
                self.assertNotRegex(message, "[가-힣]")
                outcomes.add(message)
        self.assertEqual(len(outcomes), 7)

    def test_probe_isolated_process(self):
        self.setup_bot()
        for path in (*wizard.ROOT.glob("*.py"), *wizard.ROOT.glob("core/*.py"), *wizard.ROOT.glob("setup_wizard/*.py")):
            target = self.root / path.relative_to(wizard.ROOT)
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, target)
        # Replace both external boundaries in the temporary copy.
        (self.root / "setup_wizard/wizard_pair.py").write_text("""
def _api(token, method, **kw):
    global owner, marker
    if method == 'sendMessage':
        owner = kw['chat_id']
        marker = kw['reply_markup']['inline_keyboard'][0][0]['callback_data']
        return {'chat': {'id': owner}, 'message_id': 1}
    if method == 'answerCallbackQuery':
        assert kw['callback_query_id'] == 'sample'
        return True
    assert method == 'getUpdates'
    if 'offset' in kw:
        assert kw['offset'] == 8
        return []
    return [{'update_id': 7, 'callback_query': {
        'id': 'sample', 'from': {'id': owner}, 'data': marker,
        'message': {'chat': {'id': owner, 'type': 'private'}, 'message_id': 1}}}]
""")
        with (self.root / "relay.py").open("a") as handle:
            handle.write("\ndef engine_fn(engine):\n"
                         "    assert engine == 'codex'\n"
                         "    return lambda room, prompt, route, note: prompt.split()[-1]\n")
        with patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True), \
             contextlib.redirect_stdout(self.output):
            self.assertTrue(wizard.wizard_probe.run(self.root))

    def test_retry_requires_consent(self):
        with patch("wizard_probe.run", return_value=False) as run:
            self.setup_bot(("y", "y", "1", ""))
            run.assert_called_once_with(self.root)

    def test_repair_then_retry(self):
        self.setup_bot()
        with patch("wizard_probe.run", side_effect=[False, True]) as run:
            self.setup_bot(("6", "y", "2", "y", "y", "6", "", ""), engine="claude")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(wizard.existing(self.data)["default"]["engine"], "claude")

    def test_repair_bot_cancel(self):
        with patch("wizard_probe.run", return_value=False) as run:
            self.setup_bot(("y", "y", "3", "", ""))
            run.assert_called_once_with(self.root)
