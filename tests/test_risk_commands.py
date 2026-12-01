"""Risk control command tests."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import engine  # noqa: E402
import risk  # noqa: E402


class RiskCommandTests(unittest.TestCase):
    def test_kill_and_resume_commands_are_explicit_and_non_executing(self):
        state = {"kill_switch": False, "daily_r": 0.0, "loss_streak": 0,
                 "day_opens": 0, "focus_list": []}
        with patch.object(engine, "tg_send") as send:
            engine.handle_command(None, state, "/kill@icc_bot")
            self.assertTrue(state["kill_switch"])
            self.assertIn("Existing tracked positions", send.call_args.args[0])
            engine.handle_command(None, state, "/resume")
            self.assertFalse(state["kill_switch"])
            self.assertIn("No position was opened", send.call_args.args[0])

    def test_kill_file_prevents_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            kill_file = os.path.join(tmp, "KILL")
            with open(kill_file, "w", encoding="utf-8") as handle:
                handle.write("operator stop")
            state = {"kill_switch": True, "daily_r": 0.0, "loss_streak": 0,
                     "day_opens": 0, "focus_list": []}
            with patch.dict(os.environ, {"RISK_KILL_FILE": kill_file}), patch.object(engine, "tg_send") as send:
                engine.handle_command(None, state, "/resume")
                self.assertFalse(state["kill_switch"])
                self.assertIn("remains locked", send.call_args.args[0])
                self.assertIn("kill file present", risk.kill_active(state))

    def test_risk_command_reports_entry_locks(self):
        state = {"kill_switch": True, "daily_r": -3.0, "loss_streak": 3,
                 "day_opens": 6, "focus_list": []}
        with patch.object(engine, "tg_send") as send:
            engine.handle_command(None, state, "/risk")
        message = send.call_args.args[0]
        self.assertIn("LOCKED", message)
        self.assertIn("Daily PnL", message)
        self.assertIn("daily loss limit reached", message)


if __name__ == "__main__":
    unittest.main()
