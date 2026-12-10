"""Fail-closed validation for the ICC scheduled market-data scan."""
import re
import sys
from pathlib import Path


SUMMARY = re.compile(r"\[icc\] analysed (\d+)/(\d+) symbols")
# One temporarily stale market (for example, a US index outside its session)
# should not kill an otherwise healthy scan. But a scan with less than 80%
# coverage must not report green merely because one instrument returned data.
MIN_COVERAGE = 0.80


def analysed_counts(text):
    match = SUMMARY.search(text)
    if not match:
        return None
    return tuple(map(int, match.groups()))


def assess_counts(counts):
    if counts is None:
        return False, "ICC health gate: analysed-symbol summary is missing"
    analysed, total = counts
    if total < 1 or analysed < 1 or analysed > total:
        return False, f"ICC health gate: FAIL — invalid coverage {analysed}/{total}"
    coverage = analysed / total
    if coverage < MIN_COVERAGE:
        return False, (
            f"ICC health gate: FAIL — only {analysed}/{total} symbols usable "
            f"({coverage:.0%}); minimum is {MIN_COVERAGE:.0%}"
        )
    if analysed < total:
        return True, (
            f"ICC health gate: DEGRADED — {analysed}/{total} symbols usable "
            f"({coverage:.0%}); at least {MIN_COVERAGE:.0%} required"
        )
    return True, f"ICC health gate: PASS — all {total}/{total} symbols usable"


def main(path):
    log = Path(path)
    if not log.is_file():
        print("ICC health gate: scan log is missing")
        return 1
    counts = analysed_counts(log.read_text(errors="replace"))
    ok, message = assess_counts(counts)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "main_scan.log"))
