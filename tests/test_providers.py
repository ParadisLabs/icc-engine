"""Offline tests for the ICC unified provider adapter layer."""
import lzma
import os
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

import providers  # noqa: E402


def make_bars(count=5, start=None, price=100.0, step=900):
    import time as _time
    start = (_time.time() - count * step) if start is None else start
    return [(start + i * step, price + i, price + i + 1, price + i - 1, price + i + 0.5)
            for i in range(count)]


class FakeAdapter(providers.ProviderAdapter):
    def __init__(self, name="fake", bars=None, kind="realtime", symbols=("XAUUSD",),
                 timeframes=("M15",), error=None, requires_auth=False, env=()):
        self.name = name
        self.kind = kind
        self.bars = bars
        self.symbols = tuple(symbols)
        self.timeframes = tuple(timeframes)
        self.error = error
        self.requires_auth = requires_auth
        self.auth_env = tuple(env)
        self.calls = 0

    def fetch(self, symbol, timeframe, limit=300):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.bars or [])


class ValidationAndStateTests(unittest.TestCase):
    def test_invalid_ohlc_rows_are_dropped_and_duplicates_removed(self):
        now = 1_700_000_000.0
        rows = [
            (now, 10.0, 12.0, 9.0, 11.0),
            (now, 10.0, 12.0, 9.0, 11.5),          # duplicate timestamp
            (now + 900, 11.0, 10.0, 9.0, 9.5),     # high below open -> invalid
            (now + 900, -1.0, 5.0, 1.0, 2.0),      # negative price
            (now + 1800, 11.0, 13.0, 10.0, 12.0),
        ]
        bars, completeness = providers.validate_ohlc(rows, "M15")
        self.assertEqual(len(bars), 2)
        self.assertEqual(completeness["invalid_rows"], 2)
        self.assertEqual(completeness["duplicate_removed"], 1)
        self.assertEqual(bars[0][4], 11.5)
        self.assertEqual(bars[-1][4], 12.0)

    def test_classify_state_requires_freshness_not_http_200(self):
        now = 1_700_000_000.0
        fresh = [(now - 900, 1, 2, 0.5, 1.5)]
        old = [(now - 10 * 86400, 1, 2, 0.5, 1.5)]
        self.assertEqual(providers.classify_state(fresh, "M15", "realtime", now)[0], "REALTIME")
        self.assertEqual(providers.classify_state(fresh, "M15", "delayed", now)[0], "DELAYED")
        self.assertEqual(providers.classify_state(fresh, "M15", "historical", now)[0], "HISTORICAL")
        self.assertEqual(providers.classify_state(old, "M15", "realtime", now)[0], "STALE")
        self.assertEqual(providers.classify_state([], "M15", "realtime", now)[0], "MISSING")


class ResilienceTests(unittest.TestCase):
    def test_circuit_breaker_opens_and_recovers_half_open(self):
        breaker = providers.CircuitBreaker(failure_threshold=2, reset_timeout_s=60)
        self.assertTrue(breaker.allow(now=0))
        breaker.record_failure(now=0)
        breaker.record_failure(now=1)
        self.assertFalse(breaker.allow(now=2))
        self.assertTrue(breaker.allow(now=100))
        self.assertEqual(breaker.state, "half_open")
        breaker.record_success()
        self.assertEqual(breaker.state, "closed")

    def test_rate_limiter_enforces_minute_and_day_limits(self):
        limiter = providers.RateLimiter(per_minute=2, per_day=3, clock=lambda: 1000.0)
        self.assertTrue(limiter.try_acquire(1000.0))
        limiter.record_call(1000.0)
        self.assertTrue(limiter.try_acquire(1000.0))
        limiter.record_call(1000.0)
        self.assertFalse(limiter.try_acquire(1000.0))
        status = limiter.status(1000.0)
        self.assertEqual(status["remaining_minute"], 0)
        self.assertTrue(status["exhausted"])
        # next minute window allows one more, daily cap then stops it
        self.assertTrue(limiter.try_acquire(1070.0))
        limiter.record_call(1070.0)
        self.assertFalse(limiter.try_acquire(1071.0))

    def test_backoff_is_bounded_exponential(self):
        self.assertEqual(providers.backoff_delay(0, 0.5, 8.0), 0.5)
        self.assertEqual(providers.backoff_delay(1, 0.5, 8.0), 1.0)
        self.assertEqual(providers.backoff_delay(10, 0.5, 8.0), 8.0)

    def test_failover_uses_second_provider_and_records_source_change(self):
        now = 1_700_000_000.0
        a = FakeAdapter("a", bars=make_bars(start=now - 3600))
        b = FakeAdapter("b", bars=make_bars(start=now - 3600, price=200.0))
        registry = providers.ProviderRegistry(
            adapters=[a, b], priority={"live": {"XAUUSD": ["a", "b"]}},
            now_fn=lambda: now, retry_attempts=2, sleep_fn=lambda _s: None,
        )
        first = registry.fetch("XAUUSD", "M15")
        self.assertEqual(first.source, "a")
        self.assertFalse(first.source_changed)
        a.error = providers.ProviderError("down", retryable=True)
        second = registry.fetch("XAUUSD", "M15", force_refresh=True)
        self.assertEqual(second.source, "b")
        self.assertTrue(second.source_changed)
        self.assertEqual(second.previous_source, "a")
        self.assertEqual(registry.source_changes[0]["from"], "a")
        self.assertEqual(registry.source_changes[0]["to"], "b")
        # candles come from one provider only; no blended series
        self.assertTrue(all(bar[1] >= 200.0 for bar in second.candles))

    def test_retry_is_bounded_and_uses_backoff(self):
        now = 1_700_000_000.0
        failing = FakeAdapter("a", error=providers.ProviderError("429", retryable=True, rate_limited=True))
        registry = providers.ProviderRegistry(
            adapters=[failing], priority={"live": {"XAUUSD": ["a"]}},
            now_fn=lambda: now, retry_attempts=3, base_delay=0.5, cap_delay=8.0,
            sleep_fn=lambda _s: None, breaker_threshold=10,
        )
        with self.assertRaises(providers.AllProvidersFailed):
            registry.fetch("XAUUSD", "M15")
        self.assertEqual(failing.calls, 3)
        self.assertEqual(registry.health(now)["a"]["consecutive_failures"], 3)
        self.assertEqual(registry.breakers["a"].state, "closed")

    def test_stale_candles_are_rejected_not_silently_substituted(self):
        now = 1_700_000_000.0
        old = make_bars(start=now - 10 * 86400)
        adapter = FakeAdapter("a", bars=old)
        registry = providers.ProviderRegistry(
            adapters=[adapter], priority={"live": {"XAUUSD": ["a"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        with self.assertRaises(providers.AllProvidersFailed):
            registry.fetch("XAUUSD", "M15")
        self.assertEqual(registry.health(now)["a"]["state"], "PROVIDER_ERROR")
        self.assertFalse(registry.health(now)["a"]["healthy"])
        # An explicitly historical provider labels old data HISTORICAL, never REALTIME.
        hist_adapter = FakeAdapter("h", bars=old, kind="historical")
        hist_registry = providers.ProviderRegistry(
            adapters=[hist_adapter], priority={"historical": {"XAUUSD": ["h"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        hist = hist_registry.fetch("XAUUSD", "M15", mode="historical")
        self.assertEqual(hist.state, "HISTORICAL")
        self.assertEqual(hist.source, "h")

    def test_empty_200_payload_is_not_healthy(self):
        now = 1_700_000_000.0
        adapter = FakeAdapter("a", bars=[])
        registry = providers.ProviderRegistry(
            adapters=[adapter], priority={"live": {"XAUUSD": ["a"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        with self.assertRaises(providers.AllProvidersFailed):
            registry.fetch("XAUUSD", "M15")
        health = registry.health(now)["a"]
        self.assertFalse(health["healthy"])
        self.assertNotIn(health["state"], ("REALTIME", "DELAYED", "HISTORICAL"))

    def test_missing_auth_skips_adapter_without_calling_fetch(self):
        now = 1_700_000_000.0
        adapter = FakeAdapter("td", bars=make_bars(start=now - 3600), requires_auth=True,
                              env=("ICC_TEST_MISSING_KEY",))
        registry = providers.ProviderRegistry(
            adapters=[adapter], priority={"live": {"XAUUSD": ["td"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        with patch.dict(os.environ, {"ICC_TEST_MISSING_KEY": ""}):
            with self.assertRaises(providers.AllProvidersFailed):
                registry.fetch("XAUUSD", "M15")
        self.assertEqual(adapter.calls, 0)
        health = registry.health(now)["td"]
        self.assertEqual(health["auth_status"], "missing")
        self.assertEqual(health["state"], "PROVIDER_ERROR")

    def test_cache_returns_same_result_without_second_provider_call(self):
        now = 1_700_000_000.0
        adapter = FakeAdapter("a", bars=make_bars(start=now - 3600))
        registry = providers.ProviderRegistry(
            adapters=[adapter], priority={"live": {"XAUUSD": ["a"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        first = registry.fetch("XAUUSD", "M15")
        second = registry.fetch("XAUUSD", "M15")
        self.assertEqual(adapter.calls, 1)
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)

    def test_health_record_has_required_fields(self):
        now = 1_700_000_000.0
        adapter = FakeAdapter("a", bars=make_bars(start=now - 3600))
        registry = providers.ProviderRegistry(
            adapters=[adapter], priority={"live": {"XAUUSD": ["a"]}},
            now_fn=lambda: now, retry_attempts=1, sleep_fn=lambda _s: None,
        )
        registry.fetch("XAUUSD", "M15")
        health = registry.health(now)["a"]
        for key in ("auth_status", "supported_symbols", "supported_timeframes",
                    "latest_candle_ts", "freshness_s", "latency_ms", "rate_limit",
                    "consecutive_failures", "last_success_at", "candle_completeness",
                    "price_source", "state", "healthy"):
            self.assertIn(key, health)
        self.assertTrue(health["healthy"])
        report = registry.report(now)
        self.assertIn("failover_history", report)
        self.assertIn("source_changes", report)
        self.assertIn("active_sources", report)


class AdapterTests(unittest.TestCase):
    def test_twelvedata_parses_utc_and_rejects_error_payloads(self):
        adapter = providers.TwelveDataAdapter()
        payload = {"values": [
            {"datetime": "2026-12-31 01:00:00", "open": "2", "high": "3", "low": "1", "close": "2.5"},
            {"datetime": "2026-12-31 00:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
        ]}
        with patch.dict(os.environ, {"TWELVEDATA_API": "test-key"}):
            with patch.object(providers, "_get_json", return_value=payload):
                rows = adapter.fetch("XAUUSD", "M1")
        self.assertEqual(len(rows), 2)
        self.assertLess(rows[0][0], rows[1][0])
        self.assertAlmostEqual(rows[0][4], 1.5)
        with patch.dict(os.environ, {"TWELVEDATA_API": "test-key"}):
            with patch.object(providers, "_get_json",
                              return_value={"status": "error", "code": 429, "message": "API limit reached"}):
                with self.assertRaises(providers.ProviderError) as ctx:
                    adapter.fetch("XAUUSD", "M1")
                self.assertTrue(ctx.exception.rate_limited)
            with patch.object(providers, "_get_json",
                              return_value={"status": "error", "code": 401, "message": "Invalid API key"}):
                with self.assertRaises(providers.ProviderError) as ctx:
                    adapter.fetch("XAUUSD", "M1")
                self.assertTrue(ctx.exception.auth)

    def test_twelvedata_supports_all_requested_timeframes_and_xauusd(self):
        adapter = providers.TwelveDataAdapter()
        for tf in providers.TIMEFRAMES:
            self.assertTrue(adapter.supports("XAUUSD", tf), tf)
        self.assertEqual(adapter._intervals["M1"], "1min")
        self.assertEqual(adapter._intervals["H4"], "4h")
        self.assertEqual(adapter._intervals["D1"], "1day")

    def test_dukascopy_decodes_binary_records_and_resamples(self):
        base = 1_700_000_100.0  # aligned to a 5-minute boundary
        scale = 1000.0
        records = []
        for i, price in enumerate((2000.0, 2001.0, 2002.0)):
            # offset, open, close, low, high, volume
            records.append(struct.pack(">5if", i * 60, int(price * scale), int((price + 0.5) * scale),
                                       int((price - 1.0) * scale), int((price + 1.0) * scale), 1.0))
        blob = lzma.compress(b"".join(records), format=lzma.FORMAT_ALONE)
        decoded = providers.DukascopyAdapter._decode_records(blob, base, scale)
        self.assertEqual(len(decoded), 3)
        self.assertEqual(decoded[0][0], base)
        self.assertAlmostEqual(decoded[0][1], 2000.0)
        self.assertAlmostEqual(decoded[0][2], 2001.0)  # high
        self.assertAlmostEqual(decoded[0][3], 1999.0)  # low
        self.assertAlmostEqual(decoded[0][4], 2000.5)  # close
        resampled = providers.DukascopyAdapter._resample(decoded, "M5")
        self.assertEqual(len(resampled), 1)
        self.assertAlmostEqual(resampled[0][2], 2003.0)  # max high

    def test_dukascopy_is_historical_only_and_not_live_priority(self):
        adapter = providers.DukascopyAdapter()
        self.assertEqual(adapter.kind, "historical")
        self.assertNotIn("dukascopy", providers.DEFAULT_PRIORITY["live"]["XAUUSD"])
        self.assertEqual(providers.DEFAULT_PRIORITY["live"]["XAUUSD"][0], "twelvedata")
        self.assertIn("dukascopy", providers.DEFAULT_PRIORITY["historical"]["XAUUSD"])

    def test_dukascopy_429_is_retryable(self):
        class Err(providers.ProviderError):
            pass
        with patch.object(providers, "http_get",
                          side_effect=providers.ProviderError("HTTP 429 rate limited", retryable=True,
                                                              status=429, rate_limited=True)):
            with self.assertRaises(providers.ProviderError) as ctx:
                providers.DukascopyAdapter()._download("https://example.invalid")
        self.assertTrue(ctx.exception.retryable)

    def test_alphavantage_spot_and_no_claimed_intraday(self):
        adapter = providers.AlphaVantageAdapter()
        payload = {"Realtime Currency Exchange Rate": {
            "5. Exchange Rate": "3548.78", "6. Last Refreshed": "2026-12-31 15:00:00",
            "9. Bid Price": "3548.5", "10. Ask Price": "3549.0",
        }}
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}):
            with patch.object(providers, "_get_json", return_value=payload):
                spot = adapter.fetch_spot("XAUUSD")
        self.assertAlmostEqual(spot["price"], 3548.78)
        with self.assertRaises(providers.UnsupportedRequest):
            adapter.fetch("XAUUSD", "M15")
        payload = {"Notice": "Thank you for using Alpha Vantage! Our standard API call frequency is 5 calls per minute."}
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}):
            with patch.object(providers, "_get_json", return_value=payload):
                with self.assertRaises(providers.ProviderError) as ctx:
                    adapter.fetch_spot("XAUUSD")
                self.assertTrue(ctx.exception.rate_limited)

    def test_stooq_bot_challenge_is_named(self):
        with patch.object(providers, "_get_text", return_value="<!DOCTYPE html><html>__verify</html>"):
            with self.assertRaises(providers.ProviderError) as ctx:
                providers.StooqAdapter().fetch("XAUUSD", "D1")
        self.assertIn("challenge", str(ctx.exception))

    def test_binance_crypto_klines_parse_and_symbol_guard(self):
        rows = [[1700000000000, "1", "2", "0.5", "1.5", "100"]]
        with patch.object(providers, "_get_json", return_value=rows):
            bars = providers.BinanceAdapter().fetch("BTCUSD", "H1")
        self.assertEqual(bars, [(1700000000.0, 1.0, 2.0, 0.5, 1.5)])
        with self.assertRaises(providers.UnsupportedRequest):
            providers.BinanceAdapter().fetch("XAUUSD", "H1")

    def test_yahoo_proxy_is_labelled_in_metadata(self):
        adapter = providers.YahooAdapter()
        meta = adapter.metadata()
        self.assertIn("GC=F", meta["price_source"])
        self.assertEqual(meta["kind"], "delayed")
        with patch.object(providers, "_get_json", side_effect=providers.ProviderError(
                "HTTP 429 rate limited", retryable=True, status=429, rate_limited=True)):
            with self.assertRaises(providers.ProviderError) as ctx:
                adapter.fetch("XAUUSD", "H1")
        self.assertTrue(ctx.exception.rate_limited)

    def test_fred_is_macro_reference_not_candles(self):
        adapter = providers.FredAdapter()
        self.assertTrue(adapter.macro_reference_only)
        with self.assertRaises(providers.UnsupportedRequest):
            adapter.fetch("VIXCLS", "D1")


if __name__ == "__main__":
    unittest.main()
