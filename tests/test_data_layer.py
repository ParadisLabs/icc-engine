"""Offline regression tests for ICC legacy market-data provider fallback."""
import json
import os
import sys
import unittest
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import data_layer  # noqa: E402


class DataLayerFallbackTests(unittest.TestCase):
    def setUp(self):
        data_layer._cache.clear()
        data_layer._YAHOO_COOLDOWN_UNTIL = 0.0

    def test_yahoo_429_stops_mirrored_host_retry_and_starts_cooldown(self):
        with patch.object(data_layer, "_http", side_effect=RuntimeError("HTTP 429")) as request:
            with self.assertRaisesRegex(RuntimeError, "429"):
                data_layer.yahoo_history("BTC-USD", "15m", "5d")
            self.assertEqual(request.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, "cooldown"):
                data_layer.yahoo_history("GBPUSD=X", "15m", "5d")
            self.assertEqual(request.call_count, 1)

    def test_crypto_intraday_uses_binance_fallback_after_yahoo_failure(self):
        bars = [(1700000000.0, 1.0, 2.0, 0.5, 1.5)]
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


if __name__ == "__main__":
    unittest.main()
