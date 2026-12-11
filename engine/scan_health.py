"""Fail-closed validation for the ICC scheduled market-data scan.

Coverage must reach 80%, otherwise the workflow fails: one instrument returning
data is not evidence that the market-data path is healthy. The gate also writes
a small status file (data/health/icc_scan.json) so OpsHub can show the same
verdict the workflow applied. The gate itself is unchanged.
"""
import json
import re
import sys
import time
from pathlib import Path

SUMMARY = re.compile(r"\[icc\] analysed (\d+)/(\d+) symbols")
PROVIDERS = re.compile(r"\[data\] provider health: (\{.*\})")
# One temporarily stale market (for example, a US index outside its session)
# should not kill an otherwise healthy scan. But a scan with less than 80%
# coverage must not report green merely because one instrument returned data.
MIN_COVERAGE = 0.80
STATUS_FILE = Path(__file__).resolve().parent.parent / "data" / "health" / "icc_scan.json"


def analysed_counts(text):
    match = SUMMARY.search(text)
    if not match:
        return None
    return tuple(map(int, match.groups()))


def provider_health(text):
    """The provider health JSON the engine already logs, or an empty map."""
    match = PROVIDERS.search(text)
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except ValueError:
        return {}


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


def write_status(ok, message, counts, providers):
    """Best-effort status file for OpsHub; never changes the gate result."""
    try:
        analysed, total = counts if counts else (0, 0)
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATUS_FILE.write_text(
            json.dumps(
                {
                    "state": "pass" if ok and analysed == total else ("degraded" if ok else "fail"),
                    "message": message,
                    "analysed": analysed,
                    "total": total,
                    "coverage": round(analysed / total, 3) if total else 0.0,
                    "min_coverage": MIN_COVERAGE,
                    "providers": providers,
                    "checked_at": int(time.time()),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001 — a status file must never fail the scan
        pass


def main(path):
    log = Path(path)
    if not log.is_file():
        print("ICC health gate: scan log is missing")
        write_status(False, "scan log is missing", None, {})
        return 1
    text = log.read_text(errors="replace")
    counts = analysed_counts(text)
    ok, message = assess_counts(counts)
    if ok and counts and counts[0] < counts[1]:
        print("::warning::" + message)
    print(message)
    if not ok:
        print("::error::" + message)
    write_status(ok, message, counts, provider_health(text))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "main_scan.log"))
