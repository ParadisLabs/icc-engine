import os
import sys
import unittest

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

from scan_health import analysed_counts, assess_counts, upstream_unavailable


class ScanHealthTests(unittest.TestCase):
    def test_parses_analysed_symbol_summary(self):
        self.assertEqual(analysed_counts("[icc] analysed 5/6 symbols"), (5, 6))

    def test_all_symbols_is_healthy(self):
        ok, message = assess_counts((6, 6))
        self.assertTrue(ok)
        self.assertIn("PASS", message)

    def test_one_stale_symbol_is_reported_as_degraded_but_usable(self):
        ok, message = assess_counts((5, 6))
        self.assertTrue(ok)
        self.assertIn("DEGRADED", message)

    def test_less_than_eighty_percent_fails_closed(self):
        ok, message = assess_counts((4, 6))
        self.assertFalse(ok)
        self.assertIn("minimum is 80%", message)

    def test_missing_or_impossible_counts_fail_closed(self):
        for counts in (None, (0, 6), (1, 0), (7, 6)):
            with self.subTest(counts=counts):
                ok, _ = assess_counts(counts)
                self.assertFalse(ok)


class UpstreamUnavailableTests(unittest.TestCase):
    RATE_LIMITED = (
        "[data] ^DJI 15m failed on all providers: all providers failed for ^DJI 15m: "
        "http failed https://query1.finance.yahoo.com/v8/finance/chart/^DJI: HTTP Error 429: Too Many Requests\n"
        "[data] CL=F 1d failed on all providers: all providers failed for CL=F 1d: "
        "http failed https://stooq.com/q/d/l/?s=cl=f&i=d: <urlopen error timed out>\n"
    )

    def test_rate_limit_and_timeout_are_upstream_conditions(self):
        self.assertTrue(upstream_unavailable(self.RATE_LIMITED))

    def test_engine_error_is_not_an_upstream_condition(self):
        text = (
            "[data] ^DJI 15m failed on all providers: all providers failed for ^DJI 15m: "
            "KeyError: 'chart'\n"
        )
        self.assertFalse(upstream_unavailable(text))

    def test_mixed_failures_are_not_written_off_as_upstream(self):
        text = self.RATE_LIMITED + (
            "[data] NQ=F 60m failed on all providers: all providers failed for NQ=F 60m: "
            "ValueError: bad candle\n"
        )
        self.assertFalse(upstream_unavailable(text))

    def test_no_failures_means_nothing_to_excuse(self):
        self.assertFalse(upstream_unavailable("[icc] analysed 6/6 symbols"))

    def test_stooq_bot_challenge_is_an_upstream_block(self):
        text = (
            "[data] GC=F 15m failed on all providers: all providers failed for GC=F 15m: "
            "stooq: bot challenge — provider blocks automated access\n"
        )
        self.assertTrue(upstream_unavailable(text))


if __name__ == "__main__":
    unittest.main()
