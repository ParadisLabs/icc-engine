import unittest
from decimal import Decimal

from icc_v2.dashboard import build_workspace_snapshot


class WorkspaceSnapshotTests(unittest.TestCase):
    def test_missing_quote_is_unavailable_not_zero(self):
        result = build_workspace_snapshot(watchlist=["XAUUSD"], generated_at=100)
        row = result["watchlist"][0]
        self.assertFalse(row["available"])
        self.assertIsNone(row["price"])
        self.assertEqual(row["status"], "unavailable")

    def test_quote_requires_source_and_keeps_provenance(self):
        result = build_workspace_snapshot(
            watchlist=["btcusdt"],
            quotes={"BTCUSDT": {"price": Decimal("42000.10"), "source": "binance",
                                "event_time_ms": 10, "received_at_ms": 11}},
        )
        row = result["watchlist"][0]
        self.assertTrue(row["available"])
        self.assertEqual(row["price"], "42000.10")
        self.assertEqual(row["source"], "binance")

    def test_execution_is_always_disabled_in_workspace_contract(self):
        result = build_workspace_snapshot()
        self.assertFalse(result["live_execution_enabled"])
        self.assertEqual(result["mode"], "read_only_research_and_paper")

    def test_chart_history_is_bounded_and_json_safe(self):
        result = build_workspace_snapshot(
            candles={"BTCUSDT": [{"close": Decimal("12.5")} for _ in range(600)]}
        )
        self.assertEqual(len(result["charts"]["BTCUSDT"]), 500)
        self.assertEqual(result["charts"]["BTCUSDT"][0]["close"], "12.5")

    def test_empty_backtest_is_explicitly_unavailable(self):
        result = build_workspace_snapshot()
        self.assertFalse(result["backtest"]["available"])


if __name__ == "__main__":
    unittest.main()
