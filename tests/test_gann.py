"""Offline tests for automatic Gann Square of 9 and swing detection."""
import os
import sys
import unittest

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import gann  # noqa: E402


def make_zigzag(n=120, step=3600, start=1_700_000_000.0, base=2000.0, amplitude=10.0, period=12):
    bars = []
    price = base - amplitude
    half = max(1, period // 2)
    for i in range(n):
        pos = i % period
        if pos <= half:
            target = base - amplitude + (2.0 * amplitude) * (pos / half)
        else:
            target = base + amplitude - (2.0 * amplitude) * ((pos - half) / (period - half))
        open_p = price
        close_p = target
        # Tiny directional bias keeps each turning bar's extreme unique.
        high = max(open_p, close_p) + 1.0 + (0.001 if close_p >= open_p else 0.0)
        low = min(open_p, close_p) - 1.0 - (0.001 if close_p <= open_p else 0.0)
        bars.append((start + i * step, open_p, high, low, close_p))
        price = close_p
    return bars


class GannFormulaTests(unittest.TestCase):
    def test_angle_formulas(self):
        self.assertAlmostEqual(gann.buy_angle(100.0, 81.0), 180.0)
        self.assertAlmostEqual(gann.sell_angle(100.0, 121.0), 180.0)
        self.assertAlmostEqual(gann.buy_angle(81.0, 81.0), 0.0)

    def test_angle_direction_errors(self):
        with self.assertRaises(gann.FormulaDirectionError):
            gann.buy_angle(80.0, 81.0)
        with self.assertRaises(gann.FormulaDirectionError):
            gann.sell_angle(122.0, 121.0)
        with self.assertRaises(gann.PriceDomainError):
            gann.buy_angle(0, 81.0)

    def test_owner_projection_formulas_are_literal(self):
        self.assertAlmostEqual(gann.projected_buy_level(100.0, 90.0), 90.25)
        self.assertAlmostEqual(gann.projected_sell_level(81.0, 90.0), 90.25)

    def test_projection_direction_validation_flags_supplied_convention(self):
        level = gann.projected_buy_level(100.0, 22.5)
        ok, reason = gann.validate_projection_direction("BUY", 100.0, level)
        self.assertFalse(ok)
        self.assertIn("direction mismatch", reason)
        level = gann.projected_sell_level(81.0, 22.5)
        ok, reason = gann.validate_projection_direction("SELL", 81.0, level)
        self.assertFalse(ok)
        self.assertIn("direction mismatch", reason)
        # equation-consistent reference passes the same direction check
        self.assertTrue(gann.validate_projection_direction(
            "BUY", 81.0, gann.angle_equation_buy_target(81.0, 22.5))[0])
        self.assertTrue(gann.validate_projection_direction(
            "SELL", 121.0, gann.angle_equation_sell_target(121.0, 22.5))[0])

    def test_projection_price_domain_and_angle_validation(self):
        with self.assertRaises(gann.PriceDomainError):
            gann.projected_buy_level(0.01, 22.5)  # sqrt(H) - T/180 < 0
        with self.assertRaises(gann.PriceDomainError):
            gann.projected_buy_level(100.0, 30.0)  # unsupported angle
        with self.assertRaises(gann.PriceDomainError):
            gann.projected_buy_level(-100.0, 45.0)

    def test_supported_angles(self):
        self.assertEqual(gann.ANGLES, (22.5, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 360.0))


class SwingDetectionTests(unittest.TestCase):
    def test_pivot_not_confirmed_until_right_bars_close(self):
        bars = make_zigzag(n=60)
        pivots_full = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                         min_prominence_atr=0.1, min_separation=3)
        high = next(p for p in pivots_full if p.kind == "high")
        before = gann.detect_swings(bars[:high.index + 2], left=2, right=2, atr_period=5,
                                    min_prominence_atr=0.1, min_separation=3)
        self.assertNotIn(high.index, [p.index for p in before if p.kind == "high"])
        at_confirm = gann.detect_swings(bars[:high.index + 3], left=2, right=2, atr_period=5,
                                        min_prominence_atr=0.1, min_separation=3)
        found = [p for p in at_confirm if p.kind == "high" and p.index == high.index]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].price, high.price)
        self.assertEqual(found[0].confirmed_index, high.index + 2)

    def test_confirmed_pivots_do_not_repaint_when_new_candles_arrive(self):
        bars = make_zigzag(n=80)
        first = gann.detect_swings(bars[:60], left=2, right=2, atr_period=5,
                                   min_prominence_atr=0.1, min_separation=3)
        later = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                   min_prominence_atr=0.1, min_separation=3)
        # Every pivot confirmed in the prefix is unchanged in the full series.
        for old in first:
            match = [p for p in later if p.kind == old.kind and p.index == old.index]
            self.assertEqual(len(match), 1)
            self.assertEqual(match[0].price, old.price)
            self.assertEqual(match[0].confirmed_ts, old.confirmed_ts)
            self.assertEqual(match[0].confirmed_index, old.confirmed_index)

    def test_pivots_asof_has_no_lookahead(self):
        bars = make_zigzag(n=80)
        for asof in range(30, 60, 7):
            got = gann.pivots_asof(bars, asof, left=2, right=2, atr_period=5,
                                   min_prominence_atr=0.1, min_separation=3)
            for pivot in got:
                self.assertLessEqual(pivot.confirmed_index, asof)
                self.assertLessEqual(pivot.index, asof)

    def test_atr_filter_removes_small_noise(self):
        bars = make_zigzag(n=80)
        loose = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                   min_prominence_atr=0.1, min_separation=3)
        tight = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                   min_prominence_atr=50.0, min_separation=3)
        self.assertGreater(len(loose), 0)
        self.assertEqual(len(tight), 0)

    def test_minimum_separation_filters_close_pivots(self):
        bars = make_zigzag(n=80, period=10)
        close_pivots = gann.detect_swings(bars, left=1, right=1, atr_period=3,
                                          min_prominence_atr=0.1, min_separation=1)
        separated = gann.detect_swings(bars, left=1, right=1, atr_period=3,
                                       min_prominence_atr=0.1, min_separation=12)
        self.assertGreater(len(close_pivots), len(separated))

    def test_manual_override_is_recorded(self):
        bars = make_zigzag(n=60)
        manual = [
            {"kind": "low", "index": 20, "price": 1.0},
            {"kind": "high", "index": 30, "price": 9999.0},
        ]
        pivots = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                    min_prominence_atr=0.1, min_separation=3,
                                    manual_pivots=manual)
        high, low = gann.latest_pivots(pivots)
        self.assertIsNotNone(high)
        self.assertIsNotNone(low)
        self.assertTrue(high.manual)
        self.assertEqual(high.price, 9999.0)
        self.assertEqual(low.price, 1.0)


class AnalysisTests(unittest.TestCase):
    def _analysis(self, bars=None, **kwargs):
        bars = bars or make_zigzag(n=100)
        pivots = gann.detect_swings(bars, left=2, right=2, atr_period=5,
                                    min_prominence_atr=0.1, min_separation=3)
        high, low = gann.latest_pivots(pivots)
        manual = []
        if high:
            manual.append({"kind": "high", "index": high.index, "price": high.price})
        if low:
            manual.append({"kind": "low", "index": low.index, "price": low.price})
        return gann.analyze(bars, symbol="XAUUSD", timeframe="H1", provider="test",
                            data_state="DELAYED", freshness_s=10, manual_pivots=manual, **kwargs)

    def test_analysis_exposes_required_dashboard_fields(self):
        result = self._analysis()
        for key in ("current_price", "angle", "swings", "pivot_timestamps",
                    "nearest_angle", "projected_levels", "provider", "freshness_s",
                    "confirmation_status", "confidence", "limitations", "mode"):
            self.assertIn(key, result)
        self.assertEqual(result["mode"], "research_shadow_paper")
        self.assertFalse(result["execution_enabled"])
        self.assertEqual(result["swings"]["detection_timeframe"], "H1")
        self.assertIn("buy", result["angle"])
        self.assertIn("sell", result["angle"])
        self.assertIn("owner_formula", result["projected_levels"])
        self.assertIn("angle_equation_reference", result["projected_levels"])
        self.assertTrue(any("direction validation flags it" in x for x in result["limitations"]))

    def test_analysis_does_not_present_supplied_direction_mismatch_as_valid(self):
        result = self._analysis()
        for side in ("buy", "sell"):
            for level in result["projected_levels"]["owner_formula"][side]:
                self.assertFalse(level["valid"])
                self.assertIn("direction mismatch", level["reason"])

    def test_multiple_timeframes_are_independent(self):
        bars_h1 = make_zigzag(n=100, step=3600)
        bars_d1 = make_zigzag(n=100, step=86400)
        out = gann.analyze_multi_timeframe({"H1": bars_h1, "D1": bars_d1},
                                           symbol="XAUUSD", provider="test", data_state="DELAYED")
        self.assertEqual(set(out), {"H1", "D1"})
        self.assertEqual(out["H1"]["timeframe"], "H1")
        self.assertEqual(out["D1"]["timeframe"], "D1")
        self.assertEqual(out["H1"]["swings"]["detection_timeframe"], "H1")

    def test_missing_candles_and_price_gaps_do_not_crash(self):
        bars = make_zigzag(n=100)
        # Remove a chunk and create a price gap.
        gapped = bars[:40] + bars[60:]
        shifted = [(ts, o + 300, h + 300, l + 300, c + 300) for ts, o, h, l, c in gapped[40:]]
        bars = gapped[:40] + shifted
        result = gann.analyze(bars, symbol="XAUUSD", timeframe="M15", provider="test",
                              data_state="DELAYED")
        self.assertIn("confirmation_status", result)
        self.assertIn("confidence", result)

    def test_different_provider_feeds_are_labelled_not_blended(self):
        bars = make_zigzag(n=100)
        a = gann.analyze(bars, symbol="XAUUSD", timeframe="H1", provider="twelvedata",
                         data_state="REALTIME")
        b = gann.analyze(bars, symbol="XAUUSD", timeframe="H1", provider="dukascopy",
                         data_state="HISTORICAL")
        self.assertEqual(a["provider"], "twelvedata")
        self.assertEqual(b["provider"], "dukascopy")
        self.assertNotEqual(a["data_state"], b["data_state"])

    def test_price_outside_confirmed_range_reports_angle_unavailable(self):
        bars = make_zigzag(n=100)
        low = {"kind": "low", "index": 90, "price": 99999.0}
        result = gann.analyze(bars, symbol="XAUUSD", timeframe="H1", provider="manual",
                              data_state="DELAYED", manual_pivots=[low])
        self.assertFalse(result["angle"]["buy"]["valid"])

    def test_signal_requires_all_independent_confirmations(self):
        result = self._analysis()
        full = {
            "trend": {"agree": True, "detail": "up"},
            "volatility": {"agree": True, "detail": "ok"},
            "momentum": {"agree": True, "detail": "up"},
            "support_resistance": {"agree": True, "detail": "near support"},
        }
        missing = gann.confirm_with_icc(result, {"trend": True})
        self.assertEqual(missing["action"], "NONE")
        self.assertEqual(missing["action"], "NONE")
        self.assertFalse(missing["execution_enabled"])
        confirmed = gann.confirm_with_icc(result, full)
        self.assertIn(confirmed["action"], ("BUY", "SELL", "NONE"))
        self.assertFalse(confirmed["execution_enabled"])
        self.assertFalse(confirmed["tradable"])
        self.assertEqual(confirmed["mode"], "shadow")
        disagree = dict(full)
        disagree["momentum"] = {"agree": False, "detail": "conflict"}
        self.assertEqual(gann.confirm_with_icc(result, disagree)["action"], "NONE")


if __name__ == "__main__":
    unittest.main()
