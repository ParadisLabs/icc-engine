"""Offline tests for data-quality reporting and the optional Twelve Data source."""
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import data_layer  # noqa: E402
import scan_health  # noqa: E402


class ClassifySeriesTests(unittest.TestCase):
    def test_fresh_series_is_valid(self):
        now = 1_800_000_000.0
        bars = [(now - 900 * i, 1.0, 2.0, 0.5, 1.5) for i in range(5, 0, -1)]
        result = data_layer.classify_series(bars, "15m", now=now)
        self.assertEqual(result["state"], "valid")
        self.assertEqual(result["bars"], 5)
        self.assertEqual(result["expected_interval_s"], 900)

    def test_old_last_bar_is_stale(self):
        now = 1_800_000_000.0
        bars = [(now - 9000, 1.0, 2.0, 0.5, 1.5), (now - 8000, 1.0, 2.0, 0.5, 1.5)]
        result = data_layer.classify_series(bars, "15m", now=now)
        self.assertEqual(result["state"], "stale")
        self.assertGreater(result["age_s"], 3 * 900)

    def test_slightly_late_series_is_delayed(self):
        now = 1_800_000_000.0
        bars = [(now - 1800, 1.0, 2.0, 0.5, 1.5)]
        result = data_layer.classify_series(bars, "15m", now=now)
        self.assertEqual(result["state"], "delayed")

    def test_empty_series_is_missing(self):
        result = data_layer.classify_series([], "15m")
        self.assertEqual(result["state"], "missing")
        self.assertEqual(result["bars"], 0)

    def test_gap_is_counted(self):
        now = 1_800_000_000.0
        bars = [(now - 9000, 1, 2, 0.5, 1.5), (now - 900, 1, 2, 0.5, 1.5)]
        result = data_layer.classify_series(bars, "15m", now=now)
        self.assertEqual(result["gaps"], 1)


class CachedSeriesFreshnessTests(unittest.TestCase):
    """A 15m series cached hours ago must not be replayed as if it were fresh."""

    def setUp(self):
        data_layer._cache.clear()
        data_layer._disk_loaded = False
        self.path = data_layer._CACHE_FILE
        self.backup = self.path.read_text() if self.path.exists() else None

    def tearDown(self):
        if self.backup is None:
            try:
                self.path.unlink()
            except OSError:
                pass
        else:
            self.path.write_text(self.backup)
        data_layer._cache.clear()
        data_layer._disk_loaded = False

    def test_a_stale_intraday_entry_is_not_replayed(self):
        now = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "BTC-USD|15m|5d": {"t": now - 3600, "c": [[now - 7200, 1, 2, 0.5, 1.5]]},
            "BTC-USD|1d|3mo": {"t": now - 3600, "c": [[now - 90000, 1, 2, 0.5, 1.5]]},
        }))
        data_layer._load_disk_cache()
        self.assertNotIn("BTC-USD|15m|5d", data_layer._cache)
        self.assertIn("BTC-USD|1d|3mo", data_layer._cache)

    def test_a_recent_entry_with_stale_bars_is_not_replayed(self):
        now = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            # Written one minute ago, but the provider served bars from two days ago.
            "GC=F|15m|5d": {"t": now - 60, "c": [[now - 172800, 1, 2, 0.5, 1.5]]},
        }))
        data_layer._load_disk_cache()
        self.assertNotIn("GC=F|15m|5d", data_layer._cache)


class TwelveDataTests(unittest.TestCase):
    def setUp(self):
        data_layer._cache.clear()
        data_layer._TWELVEDATA_CALLS = 0
        data_layer._TWELVEDATA_AUTH_FAILED = False
        data_layer._SOURCE_BY_KEY.clear()

    def _payload(self, rows):
        return json.dumps({"status": "ok", "values": rows})

    def test_reads_candles_newest_last(self):
        rows = [
            {"datetime": "2026-12-11 10:00:00", "open": "2.0", "high": "3.0", "low": "1.5", "close": "2.5"},
            {"datetime": "2026-12-11 09:45:00", "open": "1.0", "high": "2.2", "low": "0.9", "close": "2.0"},
        ]
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with patch.object(data_layer, "_http", return_value=self._payload(rows)):
                bars = data_layer.twelvedata_history("GC=F", "15m", "5d")
        self.assertEqual(len(bars), 2)
        # Newest last, and ordered in time.
        self.assertEqual(bars[0][1:], (1.0, 2.2, 0.9, 2.0))
        self.assertEqual(bars[1][1:], (2.0, 3.0, 1.5, 2.5))
        self.assertLess(bars[0][0], bars[1][0])

    def test_missing_key_fails_closed(self):
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                data_layer.twelvedata_history("GC=F", "15m", "5d")

    def test_unmapped_symbol_is_refused(self):
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with self.assertRaisesRegex(RuntimeError, "not mapped"):
                data_layer.twelvedata_history("NQ=F", "15m", "5d")

    def test_per_scan_budget_stops_the_fifth_call(self):
        data_layer._TWELVEDATA_CALLS = data_layer._TWELVEDATA_MAX_CALLS_PER_SCAN
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with self.assertRaisesRegex(RuntimeError, "budget"):
                data_layer.twelvedata_history("GC=F", "15m", "5d")

    def test_provider_is_skipped_without_a_key(self):
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": ""}):
            with (
                patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("provider unavailable")),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
                patch.object(data_layer, "twelvedata_history") as twelve,
            ):
                with self.assertRaisesRegex(RuntimeError, "all providers failed"):
                    data_layer.fetch_candles("GC=F", "15m", "5d", tries=1)
        twelve.assert_not_called()

    def test_provider_is_used_after_yahoo_failure_when_key_exists(self):
        bars = [(time.time() - 1800, 2000.0, 2005.0, 1995.0, 2002.0), (time.time() - 900, 2001.0, 2006.0, 1996.0, 2003.0)]
        with patch.dict(os.environ, {"TWELVEDATA_API_KEY": "test-key"}):
            with (
                patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("HTTP 429")),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
                patch.object(data_layer, "twelvedata_history", return_value=bars) as twelve,
            ):
                result = data_layer.fetch_candles("GC=F", "15m", "5d", tries=1)
        self.assertEqual(result, bars)
        twelve.assert_called_once_with("GC=F", "15m", "5d")

    def test_duplicate_timestamps_are_not_read_from_both_providers(self):
        bars = [(time.time() - 1800, 1.0, 2.0, 0.5, 1.5), (time.time() - 900, 1.1, 2.1, 0.6, 1.6)]
        with (
            patch.object(data_layer, "yahoo_history", return_value=bars),
            patch.object(data_layer, "twelvedata_history") as twelve,
        ):
            data_layer.fetch_candles("BTC-USD", "15m", "5d", tries=1)
        twelve.assert_not_called()


    def test_short_gold_series_falls_back_to_micro_gold_and_is_not_cached(self):
        now = time.time()
        fresh = [
            (now - 900 * (70 - i), 2000.0, 2005.0, 1995.0, 2002.0)
            for i in range(70)
        ]
        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": "", "TWELVEDATA_API_KEY": ""}):
            with (
                patch.object(
                    data_layer, "yahoo_history",
                    side_effect=lambda code, interval, rng: (
                        [(now - 1800, 2000.0, 2005.0, 1995.0, 2002.0)]
                        if code == "GC=F" else fresh
                    ),
                ),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
            ):
                result = data_layer.fetch_candles("GC=F", "15m", "5d", minimum_bars=60)
        self.assertEqual(len(result), 70)
        self.assertEqual(data_layer.series_source("GC=F", "15m", "5d"), "yahoo_proxy:MGC=F")
        self.assertEqual(data_layer._cache["GC=F|15m|5d"][1], fresh)

    def test_stale_dow_cash_index_falls_back_to_ym_futures_proxy(self):
        now = time.time()
        stale = [
            (now - 900 * (70 - i) - 20000, 49000.0, 49010.0, 48990.0, 49000.0)
            for i in range(70)
        ]
        fresh = [
            (now - 900 * (70 - i), 49000.0, 49010.0, 48990.0, 49000.0)
            for i in range(70)
        ]
        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": "", "TWELVEDATA_API_KEY": ""}):
            with (
                patch.object(
                    data_layer, "yahoo_history",
                    side_effect=lambda code, interval, rng: stale if code == "^DJI" else fresh,
                ),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
            ):
                result = data_layer.fetch_candles("^DJI", "15m", "5d", minimum_bars=60)
        self.assertEqual(len(result), 70)
        self.assertEqual(data_layer.series_source("^DJI", "15m", "5d"), "yahoo_proxy:YM=F")

    def test_single_bad_provider_candle_is_rejected_before_cache(self):
        now = time.time()
        one = [(now - 900, 1.0, 2.0, 0.5, 1.5)]
        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": "", "TWELVEDATA_API_KEY": ""}):
            with (
                patch.object(data_layer, "yahoo_history", return_value=one),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
            ):
                with self.assertRaisesRegex(RuntimeError, "all providers failed"):
                    data_layer.fetch_candles("CL=F", "15m", "5d", minimum_bars=60)
        self.assertNotIn("CL=F|15m|5d", data_layer._cache)

class ScanHealthQualityTests(unittest.TestCase):
    def test_quality_line_is_parsed(self):
        text = (
            "[data] quality: " + json.dumps({"counts": {"valid": 15, "stale": 1}}) + "\n"
            "[icc] analysed 6/6 symbols\n"
        )
        self.assertEqual(scan_health.series_quality(text), {"counts": {"valid": 15, "stale": 1}})

    def test_missing_quality_line_is_empty(self):
        self.assertEqual(scan_health.series_quality("[icc] analysed 6/6 symbols"), {})


if __name__ == "__main__":
    unittest.main()
