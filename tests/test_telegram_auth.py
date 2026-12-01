"""Telegram control-plane authorization tests for the legacy ICC engine."""
import os
import sys
import unittest
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import engine  # noqa: E402


class TelegramAuthorizationTests(unittest.TestCase):
    def test_polling_is_disabled_by_default_when_opshub_owns_webhook(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"}, clear=True), \
             patch.object(engine, "http_json") as request:
            self.assertEqual(engine.tg_get_updates(0), [])
        request.assert_not_called()

    def test_only_configured_chat_can_send_commands_or_callbacks(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": 999}, "from": {"id": 999}, "text": "/kill"}},
            {"update_id": 2, "message": {"chat": {"id": 123}, "from": {"id": 123}, "text": "/risk"}},
            {"update_id": 3, "callback_query": {
                "id": "bad-callback", "from": {"id": 999},
                "message": {"chat": {"id": 999}}, "data": "T|take",
            }},
            {"update_id": 4, "callback_query": {
                "id": "good-callback", "from": {"id": 123},
                "message": {"chat": {"id": 123}}, "data": "T|take",
            }},
        ]
        state = {"tg_offset": 0}
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "123"}, clear=False), \
             patch.object(engine, "tg_get_updates", return_value=updates), \
             patch.object(engine, "handle_command") as command, \
             patch.object(engine, "handle_ack") as ack, \
             patch.object(engine, "tg") as telegram:
            engine.process_updates(None, state)
        command.assert_called_once_with(None, state, "/risk")
        ack.assert_called_once_with(None, state, "T|take")
        telegram.assert_called_once_with("answerCallbackQuery", {"callback_query_id": "good-callback"})
        self.assertEqual(state["tg_offset"], 4)

    def test_optional_user_allowlist_restricts_group_chat_members(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": -1001}, "from": {"id": 55}, "text": "/kill"}},
            {"update_id": 2, "message": {"chat": {"id": -1001}, "from": {"id": 77}, "text": "/risk"}},
        ]
        state = {"tg_offset": 0}
        with patch.dict(os.environ, {
            "TELEGRAM_CHAT_ID": "-1001",
            "TELEGRAM_ALLOWED_USER_ID": "77",
        }, clear=False), patch.object(engine, "tg_get_updates", return_value=updates), \
             patch.object(engine, "handle_command") as command:
            engine.process_updates(None, state)
        command.assert_called_once_with(None, state, "/risk")

    def test_group_chat_requires_explicit_user_allowlist(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": -1001}, "from": {"id": 77}, "text": "/kill"}},
        ]
        state = {"tg_offset": 0}
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "-1001", "TELEGRAM_ALLOWED_USER_ID": ""}, clear=False), \
             patch.object(engine, "tg_get_updates", return_value=updates), \
             patch.object(engine, "handle_command") as command:
            engine.process_updates(None, state)
        command.assert_not_called()

    def test_missing_chat_allowlist_fails_closed(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": 123}, "from": {"id": 123}, "text": "/kill"}},
        ]
        state = {"tg_offset": 0}
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": ""}, clear=False), \
             patch.object(engine, "tg_get_updates", return_value=updates), \
             patch.object(engine, "handle_command") as command:
            engine.process_updates(None, state)
        command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
