"""Offline regression tests for ICC legacy market-data provider fallback."""
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import data_layer  # noqa: E402


class DataLayerFallbackTests(unittest.TestCase):
    def setUp(self):
        data_layer._cache.clear()
        data_layer._YAHOO_COOLDOWN_UNTIL = 0.0
        data_layer._OANDA_COOLDOWN_UNTIL = 0.0
        data_layer._OANDA_AUTH_FAILED = False
        data_layer._SOURCE_BY_KEY.clear()

    def test_yahoo_429_stops_mirrored_host_retry_and_starts_cooldown(self):
        with patch.object(data_layer, "_http", side_effect=RuntimeError("HTTP 429")) as request:
            with self.assertRaisesRegex(RuntimeError, "429"):
                data_layer.yahoo_history("BTC-USD", "15m", "5d")
            self.assertEqual(request.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, "cooldown"):
                data_layer.yahoo_history("GBPUSD=X", "15m", "5d")
            self.assertEqual(request.call_count, 1)

    def test_crypto_intraday_uses_binance_fallback_after_yahoo_failure(self):
        bars = [(time.time() - 1800, 1.0, 2.0, 0.5, 1.5), (time.time() - 900, 1.1, 2.1, 0.6, 1.6)]
        with (
            patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("provider unavailable")),
            patch.object(data_layer, "binance_history", return_value=bars) as binance,
        ):
            result = data_layer.fetch_candles("BTC-USD", "15m", "5d", tries=1)
        self.assertEqual(result, bars)
        binance.assert_called_once_with("BTC-USD", "15m", "5d")

    def test_binance_uses_official_public_data_host(self):
        rows = [[1700000000000, "1", "2", "0.5", "1.5", "100"]]
        with patch.object(data_layer, "_http", return_value=json.dumps(rows)) as request:
            bars = data_layer.binance_history("BTC-USD", "15m", "5d")
        self.assertIn("https://data-api.binance.vision/api/v3/klines", request.call_args.args[0])
        self.assertEqual(bars, [(1700000000.0, 1.0, 2.0, 0.5, 1.5)])

    def test_oanda_practice_history_uses_read_only_practice_candles(self):
        payload = {"candles": [{
            "time": "2026-12-02T00:00:00Z", "complete": True,
            "mid": {"o": "2000", "h": "2005", "l": "1995", "c": "2002"},
            "volume": 123,
        }]}
        captured = {}

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return json.dumps(payload).encode("utf-8")

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.headers)
            captured["timeout"] = timeout
            return Response()

        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": "test-practice-token"}):
            with patch.object(data_layer.urllib.request, "urlopen", side_effect=fake_urlopen):
                bars = data_layer.oanda_practice_history("GC=F", "15m", "5d")

        self.assertIn("https://api-fxpractice.oanda.com/v3/instruments/XAU_USD/candles", captured["url"])
        self.assertIn("granularity=M15", captured["url"])
        self.assertEqual(captured["headers"].get("Authorization"), "Bearer test-practice-token")
        self.assertNotIn("/orders", captured["url"])
        self.assertEqual(bars[0][1:], (2000.0, 2005.0, 1995.0, 2002.0))

    def test_oanda_practice_is_used_after_yahoo_failure_when_secret_exists(self):
        bars = [(time.time() - 1800, 2000.0, 2005.0, 1995.0, 2002.0), (time.time() - 900, 2001.0, 2006.0, 1996.0, 2003.0)]
        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": "test-practice-token"}):
            with (
                patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("HTTP 429")),
                patch.object(data_layer, "oanda_practice_history", return_value=bars) as oanda,
            ):
                result = data_layer.fetch_candles("GC=F", "15m", "5d", tries=1)
        self.assertEqual(result, bars)
        oanda.assert_called_once_with("GC=F", "15m", "5d")

    def test_oanda_provider_is_not_called_when_secret_is_absent(self):
        with patch.dict(os.environ, {"OANDA_PRACTICE_TOKEN": ""}):
            with (
                patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("provider unavailable")),
                patch.object(data_layer, "yahoo_reader_history", side_effect=RuntimeError("reader unavailable")),
                patch.object(data_layer, "stooq_history", side_effect=RuntimeError("stooq blocked")),
                patch.object(data_layer, "oanda_practice_history") as oanda,
            ):
                with self.assertRaisesRegex(RuntimeError, "all providers failed"):
                    data_layer.fetch_candles("GC=F", "1d", "3mo", tries=1)
        oanda.assert_not_called()

    def test_non_crypto_symbols_fall_back_to_keyless_reader_after_yahoo_429(self):
        bars = [(time.time() - 1800, 2000.0, 2005.0, 1995.0, 2002.0),
                (time.time() - 900, 2001.0, 2006.0, 1996.0, 2003.0)]
        with (
            patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("HTTP 429")),
            patch.object(data_layer, "yahoo_reader_history", return_value=bars) as reader,
        ):
            result = data_layer.fetch_candles("GC=F", "15m", "5d", tries=1)
        self.assertEqual(result, bars)
        reader.assert_called_once_with("GC=F", "15m", "5d")

    def test_dow_stale_cash_uses_fresh_futures_reader_proxy(self):
        stale = [(time.time() - 60000, 1.0, 2.0, 0.5, 1.5), (time.time() - 59000, 1.1, 2.1, 0.6, 1.6)]
        fresh = [(time.time() - 1800, 100.0, 101.0, 99.0, 100.5),
                 (time.time() - 900, 100.5, 102.0, 100.0, 101.5)]

        def reader(code, interval, rng):
            if code == "^DJI":
                return stale
            if code == "YM=F":
                return fresh
            raise AssertionError("unexpected reader code " + code)

        with (
            patch.object(data_layer, "yahoo_history", side_effect=RuntimeError("HTTP 429")),
            patch.object(data_layer, "yahoo_reader_history", side_effect=reader) as mock_reader,
        ):
            result = data_layer.fetch_candles("^DJI", "15m", "5d", tries=1)
        self.assertEqual(result, fresh)
        self.assertEqual([call.args[0] for call in mock_reader.call_args_list], ["^DJI", "YM=F"])

    def test_yahoo_reader_parses_markdown_wrapped_chart_json(self):
        payload = {"chart": {"result": [{
            "timestamp": [1700000000],
            "indicators": {"quote": [{"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5]}]},
        }]}}
        body = "Title:\n\nURL Source: https://query1.finance.yahoo.com/\n\nMarkdown Content: " + json.dumps(payload)

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return body.encode("utf-8")

        with patch.object(data_layer.urllib.request, "urlopen", return_value=Response()) as request:
            bars = data_layer.yahoo_reader_history("GC=F", "15m", "5d")
        self.assertIn("https://r.jina.ai/https://query1.finance.yahoo.com/v8/finance/chart/GC=F", request.call_args.args[0].full_url)
        self.assertEqual(bars, [(1700000000.0, 1.0, 2.0, 0.5, 1.5)])


if __name__ == "__main__":
    unittest.main()
