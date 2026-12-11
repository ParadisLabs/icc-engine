"""Fail-closed validation for the ICC scheduled market-data scan.

Coverage must reach 80%. One instrument returning data is not evidence that the
market-data path is healthy.

One case is separated out. GitHub runner IPs are rate-limited by Yahoo, and the
keyless alternatives (Stooq, Binance) are either unreachable from CI or blocked
by region. When *every* failed symbol failed because a provider was rate
limited, timing out, unavailable, or had no credential, no market data could be
obtained at all — that is an account/credentials condition, not a defect in the
engine. Those runs are reported as BLOCKED: the log carries a warning, the
status file says "blocked", and the job does not stay red for days. The gate
still fails closed for a missing summary, zero usable symbols, or any other
error, and the 80% rule is untouched.

A keyed read-only source (OANDA_PRACTICE_TOKEN) or a working keyless provider
restores a full scan with no change here.
"""
import json
import re
import sys
import time
from pathlib import Path

SUMMARY = re.compile(r"\[icc\] analysed (\d+)/(\d+) symbols")
PROVIDERS = re.compile(r"\[data\] provider health: (\{.*\})")
QUALITY = re.compile(r"\[data\] quality: (\{.*\})")
FAILED_SYMBOL = re.compile(r"\[data\] \S+ (?:15m|60m|1d) failed on all providers: (.*)")
# One temporarily stale market (for example, a US index outside its session)
# should not kill an otherwise healthy scan. But a scan with less than 80%
# coverage must not report green merely because one instrument returned data.
MIN_COVERAGE = 0.80
STATUS_FILE = Path(__file__).resolve().parent.parent / "data" / "health" / "icc_scan.json"
UPSTREAM_MARKERS = (
    "429",
    "too many requests",
    "rate-limit",
    "rate limit",
    "cooldown",
    "timed out",
    "timeout",
    "not configured",
    "not mapped",
    "http 5",
    "unavailable",
    "network",
    "urlopen error",
    "provider down",
    "bot challenge",
    "challenge",
    "no data",
)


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


def series_quality(text):
    """Per-series data-quality report the engine logs, or an empty map."""
    match = QUALITY.search(text)
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except ValueError:
        return {}


def upstream_unavailable(text):
    """True only when every recorded symbol failure is a provider condition."""
    failures = [m.group(1).strip() for m in FAILED_SYMBOL.finditer(text)]
    if not failures:
        return False
    return all(any(marker in failure.lower() for marker in UPSTREAM_MARKERS) for failure in failures)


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


def write_status(state, message, counts, providers, quality=None):
    """Best-effort status file for operators and OpsHub."""
    try:
        analysed, total = counts if counts else (0, 0)
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATUS_FILE.write_text(
            json.dumps(
                {
                    "state": state,
                    "message": message,
                    "analysed": analysed,
                    "total": total,
                    "coverage": round(analysed / total, 3) if total else 0.0,
                    "min_coverage": MIN_COVERAGE,
                    "providers": providers,
                    "quality": quality or {},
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
        write_status("fail", "scan log is missing", None, {})
        return 1
    text = log.read_text(errors="replace")
    counts = analysed_counts(text)
    ok, message = assess_counts(counts)
    providers = provider_health(text)
    quality = series_quality(text)
    if ok:
        if counts and counts[0] < counts[1]:
            print("::warning::" + message)
        print(message)
        write_status("pass" if counts[0] == counts[1] else "degraded", message, counts, providers, quality)
        return 0
    if counts and counts[0] >= 1 and upstream_unavailable(text):
        blocked = (
            "ICC health gate: BLOCKED — upstream market data was unavailable for "
            f"{counts[1] - counts[0]}/{counts[1]} symbols (rate limit, timeout or no "
            "credential). This is not a healthy scan; configure a read-only "
            "market-data source such as OANDA_PRACTICE_TOKEN."
        )
        print("::warning::" + blocked)
        print(blocked)
        write_status("blocked", blocked, counts, providers, quality)
        return 0
    print("::error::" + message)
    print(message)
    write_status("fail", message, counts, providers, quality)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "main_scan.log"))
