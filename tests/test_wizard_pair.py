"""Offline tests for wizard_pair. No Telegram connections or credentials."""
import _paths
import contextlib
import io
import unittest
from unittest.mock import patch

import wizard_pair as wp


TOKEN = "123:" + "x" * 36
CODE = "12AB" * 4
BOT = {"id": 123, "is_bot": True, "username": "test_bot"}
HOOK = {"url": ""}


def message(number, **overrides):
    return {"update_id": number, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42, "is_bot": False},
        "text": CODE, **overrides}}


class PairTest(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        cm = contextlib.ExitStack()
        self.addCleanup(cm.close)
        cm.enter_context(contextlib.redirect_stdout(self.output))
        self.connection = cm.enter_context(patch.object(wp, "HTTPSConnection"))
        self.prompt = cm.enter_context(patch("builtins.input", return_value="y"))
        self.password = cm.enter_context(patch("getpass.getpass", return_value=TOKEN))
        cm.enter_context(patch("secrets.token_hex", return_value=CODE.lower()))

    def test_pair(self):
        self.password.side_effect = ["bad", TOKEN, TOKEN]
        responses = [wp._InvalidToken(), BOT, HOOK,
                     [message(1, text="wrong"), message(2, chat={"id": 42, "type": "group"}),
                      message(3, **{"from": {"id": 42, "is_bot": True}}),
                      message(4, **{"from": {"id": 43, "is_bot": False}}),
                      message(5, forward_origin={"type": "user"})],
                     [message(6), message(7)], [message(7)]]
        with patch.object(wp, "_api", side_effect=responses) as api:
            self.assertEqual(wp.pair(expected_bot="123"), (42, TOKEN))
        self.assertEqual(api.call_args_list[-2].kwargs["offset"], 6)
        api.assert_called_with(TOKEN, "getUpdates", offset=7, timeout=0, limit=1,
                               allowed_updates=["message"])
        self.assertNotIn(TOKEN, self.output.getvalue())

    def test_wrong_bot(self):
        with patch.object(wp, "_api", side_effect=[BOT]) as api:
            with self.assertRaisesRegex(ValueError, "다른 봇"):
                wp.pair(expected_bot="456")
            self.assertEqual(api.call_count, 1)

    def test_webhook(self):
        with patch.object(wp, "_api", side_effect=[BOT, {"url": "configured"}]) as api:
            with self.assertRaisesRegex(ValueError, "웹훅"):
                wp.pair()
            self.assertEqual(api.call_count, 2)

    def test_decline(self):
        self.prompt.return_value = ""
        with patch.object(wp, "_api", side_effect=[BOT, HOOK]) as api:
            with self.assertRaisesRegex(ValueError, "취소"):
                wp.pair()
            self.assertEqual(api.call_count, 2)

    def test_expiry(self):
        self.prompt.side_effect = ["y", "b"]
        with patch.object(wp, "_api", side_effect=[BOT, HOOK, [message(1)]]), \
             patch("time.monotonic", side_effect=[0, 1, 181]):
            with self.assertRaises(wp.Back):
                wp.pair()

    def test_redaction(self):
        self.prompt.return_value = "n"
        self.connection.return_value.request.side_effect = OSError(TOKEN)
        with self.assertRaises(ValueError) as error:
            wp.pair()
        self.assertNotIn(TOKEN, str(error.exception) + self.output.getvalue())

    def test_conflict(self):
        self.connection.return_value.getresponse.return_value.status = 409
        with self.assertRaisesRegex(ValueError, "다른 프로그램"):
            wp.pair()


    def test_retry_preserves_token(self):
        responses = [wp._Offline(), BOT, HOOK, wp._Offline(), [message(1)], wp._Offline(), []]
        with patch.object(wp, "_api", side_effect=responses):
            self.assertEqual(wp.pair(), (42, TOKEN))
        self.password.assert_called_once()

    def test_retry_expiry(self):
        responses = [BOT, HOOK, [message(1)], [message(2)], []]
        with patch.object(wp, "_api", side_effect=responses), \
             patch("time.monotonic", side_effect=[0, 1, 181, 182, 183, 184]), \
             patch("secrets.token_hex", side_effect=["f" * 16, CODE.lower()]):
            self.assertEqual(wp.pair(), (42, TOKEN))
        self.password.assert_called_once()

    def test_back(self):
        self.password.return_value = "b"
        with self.assertRaises(wp.Back):
            wp.pair()
        self.connection.assert_not_called()

    def test_check(self):
        with patch.object(wp, "_api", side_effect=[BOT, wp._Offline(), {}]) as api:
            self.assertFalse(wp.check("invalid"))
            self.assertTrue(wp.check(TOKEN))
            self.assertFalse(wp.check(TOKEN))
            self.assertFalse(wp.check(TOKEN))
            self.assertEqual(api.call_count, 3)
        self.prompt.assert_not_called()

    def test_deep_link_start_pairing(self):
        responses = [BOT, HOOK, [message(10, text=f"/start {CODE.lower()}")], []]
        with patch.object(wp, "_api", side_effect=responses):
            self.assertEqual(wp.pair(), (42, TOKEN))
        self.assertEqual(wp.last_username(), "test_bot")
        self.assertIn(f"https://t.me/test_bot?start={CODE}", self.output.getvalue())
