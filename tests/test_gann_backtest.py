"""Tests for the chronological out-of-sample Gann research backtest."""
import math
import os
import sys
import unittest

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import gann_backtest  # noqa: E402


def make_trending_series(n=400, step=3600, start=1_700_000_000.0):
    bars = []
    price = 2000.0
    for i in range(n):
        drift = 0.25 * math.sin(i / 3.0) + 0.12
        open_p = price
        close_p = price + drift
        high = max(open_p, close_p) + 0.8
        low = min(open_p, close_p) - 0.8
        bars.append((start + i * step, open_p, high, low, close_p))
        price = close_p
    return bars


class BacktestTests(unittest.TestCase):
    def test_out_of_sample_is_chronological_and_honest_about_synthetic(self):
        bars = make_trending_series()
        result = gann_backtest.run_backtest(bars, symbol="XAUUSD", timeframe="H1", synthetic=True)
        self.assertTrue(result["out_of_sample"]["chronological"])
        self.assertGreater(result["out_of_sample"]["split_index"], 0)
        self.assertLess(result["out_of_sample"]["split_index"], len(bars))
        self.assertEqual(result["mode"], "research_shadow_paper")
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["evidence_strength"], "insufficient")
        self.assertIs(result["profitability_claim"], False)
        self.assertIn("costs", result)
        self.assertGreater(result["costs"]["spread_price_units_per_side"], 0)
        self.assertIn("baseline", result)
        self.assertIn("gann_assisted", result)
        self.assertIn("delta", result)

    def test_small_sample_never_claims_profitability(self):
        bars = make_trending_series(n=140)
        result = gann_backtest.run_backtest(bars, symbol="XAUUSD", timeframe="H1", synthetic=False)
        if result["gann_assisted"]["trades"] < 100:
            self.assertEqual(result["evidence_strength"], "insufficient")
            self.assertIs(result["profitability_claim"], False)

    def test_metrics_are_computed_from_trade_r_multiples(self):
        trades = [{"r_multiple": 2.0}, {"r_multiple": -1.0}, {"r_multiple": -0.5}]
        m = gann_backtest.metrics(trades)
        self.assertEqual(m["trades"], 3)
        self.assertEqual(m["wins"], 1)
        self.assertAlmostEqual(m["total_r"], 0.5)
        self.assertAlmostEqual(m["max_drawdown_r"], 1.5)
        self.assertAlmostEqual(m["profit_factor"], round(2.0 / 1.5, 4), places=4)
        empty = gann_backtest.metrics([])
        self.assertEqual(empty["trades"], 0)

    def test_requires_minimum_history(self):
        with self.assertRaises(ValueError):
            gann_backtest.run_backtest(make_trending_series(n=60))


if __name__ == "__main__":
    unittest.main()
