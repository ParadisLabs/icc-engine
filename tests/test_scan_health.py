import os
import sys
import unittest

ENGINE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "engine")
sys.path.insert(0, ENGINE_DIR)

from scan_health import analysed_counts, assess_counts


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


if __name__ == "__main__":
    unittest.main()
