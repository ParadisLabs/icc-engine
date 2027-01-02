"""Unified market-data provider adapters, health and failover for ICC.

Design goals (no new recurring cost, no live-order capability):
  * Every provider adapter reports the same health record: auth, symbols,
    timeframes, latest candle, freshness, latency, rate limits, consecutive
    failures, last success, completeness and price-source notes.
  * Requests use bounded exponential backoff, per-provider circuit breakers,
    per-provider rate limits, caching and duplicate removal.
  * Timestamps are UTC epoch seconds internally. OHLC is validated strictly
    (positive prices, high/low bounds, ordered, deduplicated).
  * The registry never mixes candles from two providers into one series.
    Every fetch records its source and any source change in an explicit
    failover / source history.
  * A provider is never called healthy only because HTTP returned 200.
    Health needs validated, non-empty and fresh-enough candles for the
    requested timeframe, otherwise the state is STALE, MISSING or
    PROVIDER_ERROR.

Public state names: REALTIME, DELAYED, HISTORICAL, STALE, MISSING,
PROVIDER_ERROR.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import lzma
import math
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# Canonical symbols and timeframes
# ---------------------------------------------------------------------------
TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")
TIMEFRAME_SECONDS = {
    "M1": 60, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H4": 14400, "D1": 86400,
}
_TF_ALIASES = {
    "1m": "M1", "1min": "M1", "m1": "M1", "1": "M1",
    "5m": "M5", "5min": "M5", "m5": "M5", "5": "M5",
    "15m": "M15", "15min": "M15", "m15": "M15", "15": "M15",
    "30m": "M30", "30min": "M30", "m30": "M30", "30": "M30",
    "1h": "H1", "60m": "H1", "60min": "H1", "h1": "H1", "1hour": "H1",
    "4h": "H4", "h4": "H4", "4hour": "H4",
    "1d": "D1", "1day": "D1", "d1": "D1", "daily": "D1", "d": "D1",
}
_SYMBOL_ALIASES = {
    "GC=F": "XAUUSD", "MGC=F": "XAUUSD", "XAU/USD": "XAUUSD",
    "XAU_USD": "XAUUSD", "XAU-USD": "XAUUSD", "GOLD": "XAUUSD",
    "SI=F": "XAGUSD", "XAG/USD": "XAGUSD", "XAG_USD": "XAGUSD",
    "GBPUSD=X": "GBPUSD", "GBP/USD": "GBPUSD", "GBP_USD": "GBPUSD",
    "^DJI": "US30", "YM=F": "US30", "DJI": "US30", "US30_USD": "US30",
    "NQ=F": "NAS100", "NDX": "NAS100", "NAS100_USD": "NAS100",
    "CL=F": "USOIL", "@CL.1": "USOIL", "WTICO_USD": "USOIL", "WTI": "USOIL",
    "BTC-USD": "BTCUSD", "BTC/USD": "BTCUSD", "BTCUSDT": "BTCUSD",
    "ETH-USD": "ETHUSD", "ETH/USD": "ETHUSD", "ETHUSDT": "ETHUSD",
}


def normalize_symbol(symbol):
    raw = str(symbol or "").strip().upper()
    return _SYMBOL_ALIASES.get(raw, raw)


def normalize_timeframe(timeframe):
    raw = str(timeframe or "").strip()
    key = raw.lower()
    if raw.upper() in TIMEFRAMES:
        return raw.upper()
    return _TF_ALIASES.get(key)


class ProviderError(RuntimeError):
    """Base provider failure with safe, non-secret diagnostics."""

    def __init__(self, message, *, retryable=False, status=None,
                 auth=False, rate_limited=False, retry_after=None):
        super().__init__(str(message)[:300])
        self.retryable = bool(retryable)
        self.status = status
        self.auth = bool(auth)
        self.rate_limited = bool(rate_limited)
        self.retry_after = retry_after


class UnsupportedRequest(ProviderError):
    """Symbol/timeframe is not supported by this adapter."""


class AllProvidersFailed(RuntimeError):
    """Every configured provider failed or was skipped for one request."""

    def __init__(self, message, attempts=None):
        super().__init__(message)
        self.attempts = list(attempts or [])


@dataclasses.dataclass
class FetchResult:
    symbol: str
    timeframe: str
    candles: list
    source: str
    state: str
    freshness_s: int
    latest_candle_ts: float
    cached: bool = False
    attempts: list = dataclasses.field(default_factory=list)
    source_changed: bool = False
    previous_source: str | None = None

    def as_dict(self):
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "source": self.source,
            "state": self.state,
            "freshness_s": self.freshness_s,
            "latest_candle_ts": self.latest_candle_ts,
            "cached": self.cached,
            "source_changed": self.source_changed,
            "previous_source": self.previous_source,
            "bars": len(self.candles),
            "attempts": list(self.attempts),
        }


# ---------------------------------------------------------------------------
# Validation, classification and small helpers
# ---------------------------------------------------------------------------
def _finite(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def validate_ohlc(rows, timeframe="M15"):
    """Strictly validate and normalize (ts, o, h, l, c) rows.

    Invalid rows are dropped and counted; duplicates keep the latest row for
    the timestamp. No values are repaired or invented.
    """
    step = TIMEFRAME_SECONDS.get(normalize_timeframe(timeframe) or timeframe, 900)
    clean = {}
    invalid = 0
    duplicates = 0
    for row in rows or []:
        try:
            if len(row) < 5:
                invalid += 1
                continue
            ts = _finite(row[0])
            o, h, l, c = (_finite(row[i]) for i in (1, 2, 3, 4))
        except (TypeError, IndexError):
            invalid += 1
            continue
        if ts is None or ts <= 0 or any(v is None or v <= 0 for v in (o, h, l, c)):
            invalid += 1
            continue
        if h < max(o, c, l) or l > min(o, c, h):
            invalid += 1
            continue
        if ts in clean:
            duplicates += 1
        clean[float(ts)] = (float(ts), o, h, l, c)
    bars = [clean[k] for k in sorted(clean)]
    gaps = 0
    for i in range(1, len(bars)):
        if bars[i][0] - bars[i - 1][0] > step * 1.5:
            gaps += 1
    span = (bars[-1][0] - bars[0][0]) if len(bars) > 1 else 0.0
    expected = int(round(span / step)) + 1 if len(bars) > 1 else len(bars)
    completeness = {
        "bars": len(bars),
        "invalid_rows": invalid,
        "duplicate_removed": duplicates,
        "gaps": gaps,
        "expected_bars": expected,
        "coverage": round(min(1.0, len(bars) / expected), 4) if expected else 0.0,
        "first_ts": bars[0][0] if bars else None,
        "last_ts": bars[-1][0] if bars else None,
        "step_s": step,
    }
    return bars, completeness


def classify_state(bars, timeframe, provider_kind="realtime", now=None):
    """Name the state of validated candles. Never treats HTTP 200 as health."""
    now = time.time() if now is None else float(now)
    step = TIMEFRAME_SECONDS.get(normalize_timeframe(timeframe) or timeframe, 900)
    if not bars:
        return "MISSING", None, None
    latest = float(bars[-1][0])
    freshness = max(0.0, now - latest)
    max_age = 3 * 86400 if (normalize_timeframe(timeframe) == "D1") else max(step * 3, 600)
    if provider_kind == "historical":
        return "HISTORICAL", int(freshness), latest
    if freshness <= step * 1.5:
        return ("REALTIME" if provider_kind == "realtime" else "DELAYED"), int(freshness), latest
    if freshness <= max_age:
        return "DELAYED", int(freshness), latest
    return "STALE", int(freshness), latest


class CircuitBreaker:
    """Per-provider bounded-failure circuit breaker."""

    def __init__(self, failure_threshold=3, reset_timeout_s=300):
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self.failures = 0
        self.opened_at = None
        self.state = "closed"

    def allow(self, now=None):
        now = time.time() if now is None else float(now)
        if self.state == "open":
            if self.opened_at is not None and now - self.opened_at >= self.reset_timeout_s:
                self.state = "half_open"
                return True
            return False
        return True

    def record_success(self):
        self.failures = 0
        self.opened_at = None
        self.state = "closed"

    def record_failure(self, now=None):
        now = time.time() if now is None else float(now)
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = now

    def as_dict(self):
        return {
            "state": self.state,
            "failures": self.failures,
            "opened_at": int(self.opened_at) if self.opened_at else None,
            "failure_threshold": self.failure_threshold,
            "reset_timeout_s": self.reset_timeout_s,
        }


class RateLimiter:
    """Sliding-window request limiter with a daily cap."""

    def __init__(self, per_minute=None, per_day=None, clock=time.time):
        self.per_minute = per_minute
        self.per_day = per_day
        self.clock = clock
        self.minute_calls = []
        self.day = None
        self.day_calls = 0

    def _roll(self, now):
        day = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).strftime("%Y-%m-%d")
        if day != self.day:
            self.day = day
            self.day_calls = 0
        self.minute_calls = [t for t in self.minute_calls if now - t < 60]
        return day

    def status(self, now=None):
        now = self.clock() if now is None else float(now)
        self._roll(now)
        remaining_minute = None if self.per_minute is None else max(0, self.per_minute - len(self.minute_calls))
        remaining_day = None if self.per_day is None else max(0, self.per_day - self.day_calls)
        wait = 0.0
        if self.per_minute is not None and len(self.minute_calls) >= self.per_minute and self.minute_calls:
            wait = max(wait, 60.0 - (now - self.minute_calls[0]))
        return {
            "per_minute": self.per_minute,
            "per_day": self.per_day,
            "used_minute": len(self.minute_calls),
            "used_day": self.day_calls,
            "remaining_minute": remaining_minute,
            "remaining_day": remaining_day,
            "retry_after_s": round(max(0.0, wait), 1),
            "exhausted": bool((remaining_minute == 0) or (remaining_day == 0)),
        }

    def try_acquire(self, now=None):
        now = self.clock() if now is None else float(now)
        self._roll(now)
        if self.per_minute is not None and len(self.minute_calls) >= self.per_minute:
            return False
        if self.per_day is not None and self.day_calls >= self.per_day:
            return False
        return True

    def record_call(self, now=None):
        now = self.clock() if now is None else float(now)
        self._roll(now)
        self.minute_calls.append(now)
        self.day_calls += 1


def backoff_delay(attempt, base=0.5, cap=8.0, factor=2.0):
    """Bounded exponential backoff; attempt is 0-based."""
    return min(cap, base * (factor ** max(0, int(attempt))))


# ---------------------------------------------------------------------------
# HTTP helper (module-level so tests can patch it)
# ---------------------------------------------------------------------------
def http_get(url, headers=None, timeout=15):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "ICC-MarketData/1.0 (research; read-only)",
            "Accept": "*/*",
            **(headers or {}),
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read(), dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        code = exc.code
        retry_after = None
        try:
            retry_after = float(exc.headers.get("Retry-After")) if exc.headers and exc.headers.get("Retry-After") else None
        except (TypeError, ValueError):
            retry_after = None
        # Capture a short, safe provider message (never the request URL or key).
        detail = ""
        try:
            body = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    detail = str(parsed.get("message") or parsed.get("error") or "")
            except ValueError:
                detail = ""
        except Exception:  # noqa: BLE001
            detail = ""
        detail = " ".join(detail.split())[:120]
        suffix = f": {detail}" if detail else ""
        if code == 429:
            raise ProviderError(f"HTTP 429 rate limited{suffix}", retryable=True, status=code,
                                rate_limited=True, retry_after=retry_after) from exc
        if code in (401, 403):
            raise ProviderError(f"HTTP {code} unauthorized{suffix}", status=code,
                                auth=(code == 401)) from exc
        if code == 404:
            raise ProviderError("HTTP 404 not found", status=code) from exc
        if code >= 500:
            raise ProviderError(f"HTTP {code} provider error{suffix}", retryable=True, status=code) from exc
        raise ProviderError(f"HTTP {code}{suffix}", status=code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"network error: {type(exc).__name__}", retryable=True) from exc


def _get_text(url, headers=None, timeout=15):
    body, _ = http_get(url, headers=headers, timeout=timeout)
    return body.decode("utf-8", "replace")


def _get_json(url, headers=None, timeout=15):
    text = _get_text(url, headers=headers, timeout=timeout)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ProviderError("invalid JSON response", retryable=False) from exc


def _parse_utc(text, formats=("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S")):
    raw = str(text or "").strip().replace("Z", "+00:00")
    if not raw:
        raise ValueError("empty timestamp")
    for fmt in formats:
        try:
            stamp = _dt.datetime.strptime(raw, fmt)
            return stamp.replace(tzinfo=_dt.timezone.utc).timestamp()
        except ValueError:
            continue
    try:
        stamp = _dt.datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_dt.timezone.utc)
        return stamp.astimezone(_dt.timezone.utc).timestamp()
    except ValueError as exc:
        raise ValueError(f"unrecognized timestamp: {raw[:40]}") from exc


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------
class ProviderAdapter:
    name = "base"
    kind = "realtime"  # realtime | delayed | historical
    price_source = "unknown"
    notes = ""
    requires_auth = False
    auth_env = ()
    symbols = ()
    timeframes = TIMEFRAMES
    macro_reference_only = False

    def auth_status(self):
        if not self.requires_auth:
            return "not_required"
        for name in self.auth_env:
            if str(os.environ.get(name, "")).strip():
                return "configured"
        # A previously rejected key stays rejected even if it is still set.
        return "rejected" if getattr(self, "_auth_rejected", False) else "missing"

    def api_key(self):
        for name in self.auth_env:
            value = str(os.environ.get(name, "")).strip()
            if value:
                return value
        raise ProviderError("authentication not configured", auth=True)

    def supports(self, symbol, timeframe):
        return normalize_symbol(symbol) in self.symbols and normalize_timeframe(timeframe) in self.timeframes

    def fetch(self, symbol, timeframe, limit=300):
        raise NotImplementedError

    def metadata(self):
        return {
            "name": self.name,
            "kind": self.kind,
            "requires_auth": self.requires_auth,
            "auth_env_names": list(self.auth_env),
            "supported_symbols": list(self.symbols),
            "supported_timeframes": list(self.timeframes),
            "price_source": self.price_source,
            "notes": self.notes,
            "macro_reference_only": self.macro_reference_only,
        }


class TwelveDataAdapter(ProviderAdapter):
    name = "twelvedata"
    kind = "realtime"
    requires_auth = True
    auth_env = ("TWELVEDATA_API", "TWELVEDATA_API_KEY")
    symbols = ("XAUUSD", "XAGUSD", "GBPUSD", "BTCUSD", "ETHUSD")
    timeframes = TIMEFRAMES
    price_source = "OHLC candles from Twelve Data time_series; REST updated minutely"
    notes = ("Free Basic plan: 8 requests/minute, 800/day. WebSocket is not assumed: "
             "only trial symbols/limited connections are offered on free plans. A 401 "
             "or 429 payload is a provider error, not market data.")
    _symbols = {"XAUUSD": "XAU/USD", "XAGUSD": "XAG/USD", "GBPUSD": "GBP/USD",
                "BTCUSD": "BTC/USD", "ETHUSD": "ETH/USD"}
    _intervals = {"M1": "1min", "M5": "5min", "M15": "15min", "M30": "30min",
                  "H1": "1h", "H4": "4h", "D1": "1day"}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._symbols or tf not in self._intervals:
            raise UnsupportedRequest(f"twelvedata: unsupported {sym} {tf}")
        key = self.api_key()
        params = urllib.parse.urlencode({
            "symbol": self._symbols[sym], "interval": self._intervals[tf],
            "outputsize": max(2, min(int(limit or 300), 5000)),
            "timezone": "UTC", "apikey": key,
        })
        payload = _get_json(f"https://api.twelvedata.com/time_series?{params}", timeout=20)
        if isinstance(payload, dict) and payload.get("status") == "error":
            message = str(payload.get("message") or "error")
            code = payload.get("code")
            if code == 429 or "limit" in message.lower() or "credits" in message.lower():
                raise ProviderError(f"twelvedata: {message[:120]}", retryable=True,
                                    status=429, rate_limited=True)
            if code == 401 or "api key" in message.lower() or "apikey" in message.lower():
                self._auth_rejected = True
                raise ProviderError(f"twelvedata: {message[:120]}", status=401, auth=True)
            raise ProviderError(f"twelvedata: {message[:120]}")
        rows = payload.get("values") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ProviderError(f"twelvedata: empty time_series for {sym} {tf}")
        out = []
        for row in reversed(rows):
            try:
                ts = _parse_utc(row.get("datetime"))
                o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            except (KeyError, TypeError, ValueError):
                continue
            out.append((ts, o, h, l, c))
        if not out:
            raise ProviderError(f"twelvedata: no parseable candles for {sym} {tf}")
        return out


class DukascopyAdapter(ProviderAdapter):
    name = "dukascopy"
    kind = "historical"
    requires_auth = False
    symbols = ("XAUUSD", "XAGUSD", "GBPUSD", "EURUSD", "USDJPY")
    timeframes = TIMEFRAMES
    price_source = "Dukascopy bank historical BID candles (LZMA .bi5 files)"
    notes = ("Free historical data feed. Latest published bars can lag and are "
             "revised; this adapter is for historical research and backtesting "
             "and is not a real-time execution reference. Months in the URL "
             "are zero-based. Request pacing is polite to avoid HTTP 429.")
    _scale = {"XAUUSD": 1000.0, "XAGUSD": 1000.0, "GBPUSD": 100000.0,
              "EURUSD": 100000.0, "USDJPY": 1000.0}
    _min_gap_s = 0.8
    _last_request_at = 0.0

    def _download(self, url):
        gap = self._min_gap_s - (time.time() - self._last_request_at)
        if gap > 0:
            time.sleep(gap)
        try:
            return http_get(url, timeout=45)[0]
        finally:
            self._last_request_at = time.time()

    @staticmethod
    def _decode_records(blob, base_ts, scale):
        if not blob:
            return []
        try:
            raw = lzma.decompress(blob, format=lzma.FORMAT_ALONE)
        except lzma.LZMAError:
            try:
                raw = lzma.decompress(blob, format=lzma.FORMAT_AUTO)
            except lzma.LZMAError as exc:
                raise ProviderError("dukascopy: invalid compressed file") from exc
        if len(raw) % 24 != 0:
            raise ProviderError("dukascopy: truncated candle file")
        out = []
        # Candle record: start offset (s), open, close, low, high (ints), volume (f32).
        for i in range(0, len(raw), 24):
            offset, o, c, l, h, _vol = struct.unpack(">5if", raw[i:i + 24])
            ts = base_ts + float(offset)
            o, c, l, h = (v / scale for v in (o, c, l, h))
            out.append((ts, o, h, l, c))
        return out

    def fetch_day_minutes(self, symbol, day):
        sym = normalize_symbol(symbol)
        scale = self._scale.get(sym)
        if scale is None:
            raise UnsupportedRequest(f"dukascopy: unsupported {sym}")
        start = _dt.datetime(day.year, day.month, day.day, tzinfo=_dt.timezone.utc)
        url = (f"https://datafeed.dukascopy.com/datafeed/{sym}/{start.year}/"
               f"{start.month - 1:02d}/{start.day:02d}/BID_candles_min_1.bi5")
        try:
            blob = self._download(url)
        except ProviderError as exc:
            if exc.status == 404:
                return []
            raise
        return self._decode_records(blob, start.timestamp(), scale)

    def fetch_month_hours(self, symbol, year, month0):
        sym = normalize_symbol(symbol)
        scale = self._scale.get(sym)
        if scale is None:
            raise UnsupportedRequest(f"dukascopy: unsupported {sym}")
        start = _dt.datetime(year, month0 + 1, 1, tzinfo=_dt.timezone.utc)
        url = (f"https://datafeed.dukascopy.com/datafeed/{sym}/{year}/"
               f"{month0:02d}/BID_candles_hour_1.bi5")
        try:
            blob = self._download(url)
        except ProviderError as exc:
            if exc.status == 404:
                return []
            raise
        return self._decode_records(blob, start.timestamp(), scale)

    @staticmethod
    def _resample(bars, timeframe):
        tf = normalize_timeframe(timeframe)
        step = TIMEFRAME_SECONDS[tf]
        if tf == "M1":
            return bars
        buckets = {}
        for ts, o, h, l, c in bars:
            key = int(ts // step) * step
            if key not in buckets:
                buckets[key] = [key, o, h, l, c]
            else:
                b = buckets[key]
                b[2] = max(b[2], h)
                b[3] = min(b[3], l)
                b[4] = c
        return [tuple(buckets[k]) for k in sorted(buckets)]

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self.symbols or tf not in TIMEFRAMES:
            raise UnsupportedRequest(f"dukascopy: unsupported {sym} {tf}")
        need = max(2, int(limit or 300))
        day = _dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=1)
        bars = []
        if tf in ("M1", "M5", "M15", "M30"):
            # M1 files are one UTC day each; walk back until enough bars.
            for _ in range(10):
                if day.weekday() < 5:
                    bars = self.fetch_day_minutes(sym, day) + bars
                if len(self._resample(bars, tf)) >= need:
                    break
                day -= _dt.timedelta(days=1)
            return self._resample(bars, tf)[-need:]
        # H1/H4/D1 come from monthly hourly files.
        year, month0 = day.year, day.month - 1
        raw_hours = []
        for _ in range(18):
            raw_hours = self.fetch_month_hours(sym, year, month0) + raw_hours
            if len(raw_hours) >= need * (4 if tf == "D1" else 1):
                break
            month0 -= 1
            if month0 < 0:
                month0 = 11
                year -= 1
        return self._resample(raw_hours, tf)[-need:]


class AlphaVantageAdapter(ProviderAdapter):
    name = "alphavantage"
    kind = "historical"
    requires_auth = True
    auth_env = ("ALPHAVANTAGE_API_KEY", "ALPHA_VANTAGE_API_KEY")
    symbols = ("XAUUSD", "XAGUSD")
    timeframes = ("D1",)
    price_source = "Alpha Vantage GOLD_SILVER_SPOT / GOLD_SILVER_HISTORY (gold/silver price, not full OHLC)"
    notes = ("Free tier uses GOLD_SILVER_SPOT and daily/weekly/monthly "
             "GOLD_SILVER_HISTORY. Intraday FX is documented as premium. "
             "History exposes a single price series, so it is not passed off "
             "as strict OHLC candles; free intraday XAUUSD is not claimed.")
    macro_reference_only = True

    def _query(self, params):
        key = self.api_key()
        query = urllib.parse.urlencode({**params, "apikey": key})
        payload = _get_json(f"https://www.alphavantage.co/query?{query}", timeout=20)
        if isinstance(payload, dict):
            for key_name in ("Note", "Information", "Notice"):
                text = str(payload.get(key_name) or "")
                if text:
                    lower = text.lower()
                    if "premium" in lower:
                        raise ProviderError(f"alphavantage: premium endpoint ({text[:100]})")
                    if "limit" in lower or "frequency" in lower or "calls per minute" in lower:
                        raise ProviderError(f"alphavantage: {text[:100]}",
                                            retryable=True, status=429, rate_limited=True)
                    raise ProviderError(f"alphavantage: {text[:100]}")
            if payload.get("Error Message"):
                message = str(payload["Error Message"])
                raise ProviderError(f"alphavantage: {message[:100]}",
                                    auth=("apikey" in message.lower()))
        return payload

    def fetch_spot(self, symbol):
        sym = normalize_symbol(symbol)
        if sym not in self.symbols:
            raise UnsupportedRequest(f"alphavantage: unsupported {sym}")
        code = "XAU" if sym == "XAUUSD" else "XAG"
        payload = self._query({"function": "GOLD_SILVER_SPOT", "symbol": code})
        quote = (payload or {}).get("Realtime Currency Exchange Rate") or {}
        try:
            price = float(quote["5. Exchange Rate"])
            ts = _parse_utc(quote.get("6. Last Refreshed"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError(f"alphavantage: unparseable spot quote for {sym}") from exc
        return {"symbol": sym, "price": price, "ts": ts,
                "bid": quote.get("9. Bid Price"), "ask": quote.get("10. Ask Price")}

    def fetch(self, symbol, timeframe, limit=300):
        # Strict OHLC is not available from the free gold/silver history feed.
        raise UnsupportedRequest("alphavantage: history is price-only, not strict OHLC")

    def fetch_history_prices(self, symbol, interval="daily"):
        sym = normalize_symbol(symbol)
        code = "XAU" if sym == "XAUUSD" else "XAG"
        payload = self._query({"function": "GOLD_SILVER_HISTORY", "symbol": code, "interval": interval})
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            rows = payload.get("prices") if isinstance(payload, dict) else None
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            raw_ts = row.get("date") or row.get("timestamp")
            raw_price = row.get("price") or row.get("value") or row.get("close")
            try:
                out.append((_parse_utc(raw_ts), float(raw_price)))
            except (TypeError, ValueError):
                continue
        if not out:
            raise ProviderError(f"alphavantage: no history rows for {sym}")
        return sorted(out)


class YahooAdapter(ProviderAdapter):
    name = "yahoo"
    kind = "delayed"
    requires_auth = False
    symbols = ("XAUUSD", "XAGUSD", "GBPUSD", "US30", "NAS100", "USOIL", "BTCUSD", "ETHUSD")
    timeframes = TIMEFRAMES
    price_source = "Yahoo Finance chart JSON (unofficial; XAUUSD mapped to GC=F gold futures proxy)"
    notes = ("Unofficial endpoint, rate-limits shared runner IPs (HTTP 429). "
             "XAUUSD uses GC=F (gold futures), not spot XAU/USD. H4 is "
             "aggregated from H1 bars and the aggregation is recorded.")
    _symbols = {"XAUUSD": "GC=F", "XAGUSD": "SI=F", "GBPUSD": "GBPUSD=X", "US30": "^DJI",
                "NAS100": "NQ=F", "USOIL": "CL=F", "BTCUSD": "BTC-USD", "ETHUSD": "ETH-USD"}
    _intervals = {"M1": ("1m", "5d"), "M5": ("5m", "5d"), "M15": ("15m", "1mo"),
                  "M30": ("30m", "1mo"), "H1": ("1h", "3mo"), "H4": ("1h", "3mo"),
                  "D1": ("1d", "1y")}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._symbols or tf not in self._intervals:
            raise UnsupportedRequest(f"yahoo: unsupported {sym} {tf}")
        code = self._symbols[sym]
        interval, rng = self._intervals[tf]
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(code)}?interval={interval}&range={rng}"
        payload = _get_json(url, timeout=15)
        try:
            result = payload["chart"]["result"][0]
            quote = result["indicators"]["quote"][0]
            stamps = result.get("timestamp") or []
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"yahoo: unexpected payload for {sym}") from exc
        rows = []
        for k, ts in enumerate(stamps):
            try:
                o, h, l, c = (quote[key][k] for key in ("open", "high", "low", "close"))
            except (KeyError, IndexError, TypeError):
                continue
            if None in (o, h, l, c):
                continue
            rows.append((float(ts), float(o), float(h), float(l), float(c)))
        if not rows:
            raise ProviderError(f"yahoo: empty candles for {sym} {tf}")
        if tf == "H4":
            step = TIMEFRAME_SECONDS["H4"]
            buckets = {}
            for ts, o, h, l, c in rows:
                key = int(ts // step) * step
                if key not in buckets:
                    buckets[key] = [key, o, h, l, c]
                else:
                    b = buckets[key]
                    b[2] = max(b[2], h)
                    b[3] = min(b[3], l)
                    b[4] = c
            rows = [tuple(buckets[k]) for k in sorted(buckets)]
        return rows


class StooqAdapter(ProviderAdapter):
    name = "stooq"
    kind = "historical"
    requires_auth = False
    symbols = ("XAUUSD", "XAGUSD", "GBPUSD", "US30", "BTCUSD")
    timeframes = ("D1",)
    price_source = "Stooq daily CSV (unofficial; delayed end-of-day)"
    notes = "Daily history only. Stooq may return a JavaScript/bot challenge instead of CSV."

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self.symbols or tf != "D1":
            raise UnsupportedRequest(f"stooq: unsupported {sym} {tf}")
        code = {"XAUUSD": "xauusd", "XAGUSD": "xagusd", "GBPUSD": "gbpusd",
                "US30": "^dji", "BTCUSD": "btcusd"}[sym]
        text = _get_text(f"https://stooq.com/q/d/l/?s={urllib.parse.quote(code)}&i=d", timeout=15)
        if "__verify" in text or text.lstrip().startswith("<!DOCTYPE") or text.lstrip().startswith("<html"):
            raise ProviderError("stooq: bot challenge blocks automated access")
        lines = [line for line in text.strip().splitlines() if line.strip()]
        if len(lines) < 2 or not lines[0].lower().startswith("date"):
            raise ProviderError(f"stooq: no data for {sym}")
        rows = []
        for line in lines[1:]:
            parts = line.split(",")
            if len(parts) < 5:
                continue
            try:
                ts = _parse_utc(parts[0])
                o, h, l, c = (float(x) for x in parts[1:5])
            except (TypeError, ValueError):
                continue
            rows.append((ts, o, h, l, c))
        if not rows:
            raise ProviderError(f"stooq: empty parse for {sym}")
        return rows


class BinanceAdapter(ProviderAdapter):
    name = "binance"
    kind = "realtime"
    requires_auth = False
    symbols = ("BTCUSD", "ETHUSD")
    timeframes = TIMEFRAMES
    price_source = "Binance public data-only klines (crypto spot, no account endpoints)"
    notes = "Crypto only. Uses data-api.binance.vision; no keys, accounts or orders."
    _symbols = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}
    _intervals = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m",
                  "H1": "1h", "H4": "4h", "D1": "1d"}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._symbols or tf not in self._intervals:
            raise UnsupportedRequest(f"binance: unsupported {sym} {tf}")
        params = urllib.parse.urlencode({
            "symbol": self._symbols[sym], "interval": self._intervals[tf],
            "limit": max(2, min(int(limit or 300), 1000)),
        })
        payload = _get_json(f"https://data-api.binance.vision/api/v3/klines?{params}", timeout=15)
        if not isinstance(payload, list) or not payload:
            raise ProviderError(f"binance: empty klines for {sym}")
        rows = []
        for r in payload:
            try:
                rows.append((float(r[0]) / 1000.0, float(r[1]), float(r[2]),
                             float(r[3]), float(r[4])))
            except (IndexError, TypeError, ValueError):
                continue
        if not rows:
            raise ProviderError(f"binance: unparseable klines for {sym}")
        return rows


class CoinGeckoAdapter(ProviderAdapter):
    name = "coingecko"
    kind = "delayed"
    requires_auth = False
    symbols = ("BTCUSD", "ETHUSD")
    timeframes = ("H4", "D1")
    price_source = "CoinGecko public OHLC (4-hour granularity in the free endpoint)"
    notes = "Public rate-limited endpoint. Free OHLC granularity is 4 hours; values are aggregated by bucket."
    _coins = {"BTCUSD": "bitcoin", "ETHUSD": "ethereum"}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._coins or tf not in self.timeframes:
            raise UnsupportedRequest(f"coingecko: unsupported {sym} {tf}")
        days = 30 if tf == "H4" else 365
        payload = _get_json(
            f"https://api.coingecko.com/api/v3/coins/{self._coins[sym]}/ohlc?vs_currency=usd&days={days}",
            timeout=20,
        )
        rows = []
        for r in payload or []:
            try:
                rows.append((float(r[0]) / 1000.0, float(r[1]), float(r[2]),
                             float(r[3]), float(r[4])))
            except (IndexError, TypeError, ValueError):
                continue
        if not rows:
            raise ProviderError(f"coingecko: empty OHLC for {sym}")
        if tf == "D1":
            rows = DukascopyAdapter._resample(rows, "D1")
        return rows


class CnbcAdapter(ProviderAdapter):
    name = "cnbc"
    kind = "delayed"
    requires_auth = False
    symbols = ("XAUUSD", "GBPUSD", "US30", "NAS100", "USOIL")
    timeframes = ("M15", "M30", "H1", "D1")
    price_source = "CNBC public chart JSON (unofficial proxies: @GC.1, GBP=, .DJI, .NDX, @CL.1)"
    notes = ("Keyless fallback that aggregates CNBC 5-minute bars for intraday. "
             "Some networks receive HTTP 403. XAUUSD uses the @GC.1 gold proxy, "
             "not spot XAU/USD.")
    _symbols = {"XAUUSD": "@GC.1", "GBPUSD": "GBP=", "US30": ".DJI",
                "NAS100": ".NDX", "USOIL": "@CL.1"}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._symbols or tf not in self.timeframes:
            raise UnsupportedRequest(f"cnbc: unsupported {sym} {tf}")
        rng = "1M" if tf == "D1" else "5D"
        url = (f"https://ts-api.cnbc.com/harmony/app/charts/{rng}.json"
               f"?symbol={urllib.parse.quote(self._symbols[sym], safe='')}&offers=false")
        payload = _get_json(url, timeout=20)
        try:
            raw = (payload.get("barData") or {}).get("priceBars") or []
        except AttributeError as exc:
            raise ProviderError("cnbc: invalid chart payload") from exc
        rows = []
        for row in raw:
            try:
                ts = float(row["tradeTimeinMills"]) / 1000.0
                o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            except (KeyError, TypeError, ValueError):
                continue
            rows.append((ts, o, h, l, c))
        if not rows:
            raise ProviderError(f"cnbc: no usable candles for {sym}")
        rows.sort(key=lambda r: r[0])
        if tf != "D1":
            rows = DukascopyAdapter._resample(rows, tf)
        return rows


class OandaPracticeAdapter(ProviderAdapter):
    name = "oanda_practice"
    kind = "realtime"
    requires_auth = True
    auth_env = ("OANDA_PRACTICE_TOKEN",)
    symbols = ("XAUUSD", "XAGUSD", "GBPUSD", "US30", "NAS100", "USOIL")
    timeframes = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")
    price_source = "OANDA practice account v3 candles, mid prices (read-only)"
    notes = ("Practice host only, candle GET endpoint only. Mid candles; volume "
             "is ignored because it counts price updates. Never reads accounts "
             "or calls order/position endpoints.")
    _symbols = {"XAUUSD": "XAU_USD", "XAGUSD": "XAG_USD", "GBPUSD": "GBP_USD",
                "US30": "US30_USD", "NAS100": "NAS100_USD", "USOIL": "WTICO_USD"}
    _granularity = {"M1": "M1", "M5": "M5", "M15": "M15", "M30": "M30",
                    "H1": "H1", "H4": "H4", "D1": "D"}

    def fetch(self, symbol, timeframe, limit=300):
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if sym not in self._symbols or tf not in self._granularity:
            raise UnsupportedRequest(f"oanda_practice: unsupported {sym} {tf}")
        token = self.api_key()
        count = 365 if tf == "D1" else max(2, min(int(limit or 300), 500))
        query = urllib.parse.urlencode({"granularity": self._granularity[tf], "count": count, "price": "M"})
        url = f"https://api-fxpractice.oanda.com/v3/instruments/{self._symbols[sym]}/candles?{query}"
        try:
            payload = _get_json(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        except ProviderError as exc:
            if exc.auth:
                self._auth_rejected = True
            raise
        rows = []
        for row in (payload or {}).get("candles") or []:
            if not isinstance(row, dict) or row.get("complete") is not True:
                continue
            mid = row.get("mid")
            if not isinstance(mid, dict):
                continue
            try:
                ts = _parse_utc(row.get("time"))
                o, h, l, c = (float(mid[k]) for k in ("o", "h", "l", "c"))
            except (KeyError, TypeError, ValueError):
                continue
            rows.append((ts, o, h, l, c))
        if not rows:
            raise ProviderError(f"oanda_practice: no complete candles for {sym}")
        return rows


class FredAdapter(ProviderAdapter):
    name = "fred"
    kind = "historical"
    requires_auth = False
    symbols = ("VIXCLS", "DGS10", "DGS2", "T10Y2Y", "DFF")
    timeframes = ()
    price_source = "FRED public CSV macro series (VIX/yields), not a candle feed"
    notes = "Macro reference only. FRED does not provide OHLC candles for XAU/USD."
    macro_reference_only = True

    def fetch(self, symbol, timeframe, limit=300):
        if normalize_symbol(symbol) not in self.symbols:
            raise UnsupportedRequest(f"fred: unsupported series {symbol}")
        raise UnsupportedRequest("fred: macro reference series, not OHLC candles")

    def fetch_series(self, series_id, last_n=60):
        code = str(series_id or "").strip().upper()
        if code not in self.symbols:
            raise UnsupportedRequest(f"fred: unsupported series {code}")
        text = _get_text(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={urllib.parse.quote(code)}", timeout=20)
        points = []
        for line in text.strip().splitlines()[1:]:
            parts = line.split(",")
            if len(parts) < 2:
                continue
            try:
                points.append((parts[0], float(parts[1].strip())))
            except ValueError:
                continue
        if not points:
            raise ProviderError(f"fred: no values for {code}")
        return points[-max(1, int(last_n)):]


# ---------------------------------------------------------------------------
# Registry: priority, failover, health
# ---------------------------------------------------------------------------
DEFAULT_PRIORITY = {
    "live": {
        "XAUUSD": ["twelvedata", "oanda_practice", "yahoo", "cnbc"],
        "XAGUSD": ["twelvedata", "oanda_practice", "yahoo", "cnbc"],
        "GBPUSD": ["twelvedata", "oanda_practice", "yahoo", "cnbc"],
        "US30": ["oanda_practice", "yahoo", "cnbc"],
        "NAS100": ["oanda_practice", "yahoo", "cnbc"],
        "USOIL": ["oanda_practice", "yahoo", "cnbc"],
        "BTCUSD": ["binance", "twelvedata", "yahoo", "coingecko"],
        "ETHUSD": ["binance", "twelvedata", "yahoo", "coingecko"],
    },
    "historical": {
        "XAUUSD": ["dukascopy", "stooq", "alphavantage"],
        "XAGUSD": ["dukascopy", "stooq", "alphavantage"],
        "GBPUSD": ["dukascopy", "stooq"],
        "US30": ["stooq"],
        "BTCUSD": ["binance", "stooq"],
    },
    "diagnostic": {
        "*": ["twelvedata", "oanda_practice", "yahoo", "stooq", "binance",
              "coingecko", "cnbc", "dukascopy", "alphavantage", "fred"],
    },
}

# Cache TTL by timeframe for successful live results (seconds).
DEFAULT_TTL = {"M1": 30, "M5": 60, "M15": 120, "M30": 180, "H1": 300, "H4": 600, "D1": 1800}


class ProviderRegistry:
    """Priority-ordered provider registry with health, breaker and failover."""

    def __init__(self, adapters=None, priority=None, now_fn=time.time,
                 retry_attempts=3, base_delay=0.5, cap_delay=8.0, sleep_fn=time.sleep,
                 breaker_threshold=3, breaker_reset_s=300, ttl=None):
        self.adapters = {a.name: a for a in (adapters or default_adapters())}
        self.priority = priority or self._priority_from_env()
        self.now_fn = now_fn
        self.retry_attempts = max(1, int(retry_attempts))
        self.base_delay = base_delay
        self.cap_delay = cap_delay
        self.sleep_fn = sleep_fn
        self.ttl = dict(DEFAULT_TTL if ttl is None else ttl)
        self._lock = threading.Lock()
        self.breakers = {n: CircuitBreaker(breaker_threshold, breaker_reset_s) for n in self.adapters}
        self.limiters = {
            "twelvedata": RateLimiter(per_minute=8, per_day=800, clock=now_fn),
            "alphavantage": RateLimiter(per_minute=5, per_day=25, clock=now_fn),
        }
        self.cache = {}
        self.series_source = {}
        self.source_changes = []
        self.failover_history = []
        self.stats = {
            name: {
                "provider": name,
                "state": "MISSING",
                "auth_status": adapter.auth_status(),
                "latency_ms": None,
                "last_success_at": None,
                "last_error": None,
                "consecutive_failures": 0,
                "latest_candle_ts": None,
                "freshness_s": None,
                "completeness": {},
            }
            for name, adapter in self.adapters.items()
        }

    @staticmethod
    def _priority_from_env():
        raw = str(os.environ.get("ICC_PROVIDER_PRIORITY", "")).strip()
        if not raw:
            return json.loads(json.dumps(DEFAULT_PRIORITY))
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                merged = json.loads(json.dumps(DEFAULT_PRIORITY))
                for mode, mapping in parsed.items():
                    if isinstance(mapping, dict):
                        merged.setdefault(mode, {}).update(mapping)
                return merged
        except ValueError:
            pass
        return json.loads(json.dumps(DEFAULT_PRIORITY))

    def order_for(self, symbol, timeframe, mode="live"):
        sym = normalize_symbol(symbol)
        table = self.priority.get(mode) or self.priority.get("live") or {}
        names = table.get(sym) or table.get("*") or []
        out = []
        for name in names:
            adapter = self.adapters.get(name)
            if adapter and adapter.supports(sym, timeframe):
                out.append(adapter)
        return out

    def _record_failure(self, name, error, now, state="PROVIDER_ERROR", completeness=None):
        stat = self.stats[name]
        stat["consecutive_failures"] += 1
        stat["last_error"] = str(error)[:300]
        stat["state"] = state
        if completeness is not None:
            stat["completeness"] = completeness
        self.breakers[name].record_failure(now)

    def _record_success(self, name, result, now, latency_ms, completeness):
        adapter = self.adapters[name]
        stat = self.stats[name]
        stat["state"] = result["state"]
        stat["auth_status"] = adapter.auth_status()
        stat["latency_ms"] = int(latency_ms)
        stat["last_success_at"] = int(now)
        stat["last_error"] = None
        stat["consecutive_failures"] = 0
        stat["latest_candle_ts"] = int(result["latest_candle_ts"])
        stat["freshness_s"] = int(result["freshness_s"])
        stat["completeness"] = completeness
        self.breakers[name].record_success()

    def fetch(self, symbol, timeframe, *, mode="live", limit=300, now=None,
              allow_stale=False, force_refresh=False):
        """Fetch one contiguous series from a single provider.

        The returned candles always come from one provider. Failover switches
        are recorded; candles are never merged across providers.
        """
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if tf is None:
            raise UnsupportedRequest(f"unsupported timeframe: {timeframe}")
        now = self.now_fn() if now is None else float(now)
        cache_key = f"{mode}|{sym}|{tf}"
        if not force_refresh:
            hit = self.cache.get(cache_key)
            ttl = self.ttl.get(tf, 120) if mode == "live" else 0
            if hit and ttl and now - hit["fetched_at"] <= ttl:
                return dataclasses.replace(hit["result"], cached=True)

        candidates = self.order_for(sym, tf, mode)
        if not candidates:
            raise AllProvidersFailed(f"no provider configured for {sym} {tf} ({mode})", [])
        attempts = []
        last_error = None
        for adapter in candidates:
            name = adapter.name
            stat = self.stats[name]
            stat["auth_status"] = adapter.auth_status()
            if adapter.requires_auth and stat["auth_status"] != "configured":
                err = "authentication not configured" if stat["auth_status"] == "missing" else f"authentication {stat['auth_status']}"
                self._record_failure(name, err, now, "PROVIDER_ERROR")
                attempts.append({"provider": name, "ok": False, "reason": err, "skipped": True})
                last_error = err
                self.failover_history.append({
                    "at": int(now), "symbol": sym, "timeframe": tf, "provider": name,
                    "event": "skipped", "reason": err,
                })
                continue
            breaker = self.breakers[name]
            if not breaker.allow(now):
                reason = "circuit_open"
                attempts.append({"provider": name, "ok": False, "reason": reason, "skipped": True})
                last_error = reason
                self.failover_history.append({
                    "at": int(now), "symbol": sym, "timeframe": tf, "provider": name,
                    "event": "skipped", "reason": reason,
                })
                continue
            limiter = self.limiters.get(name)
            if limiter is not None and not limiter.try_acquire(now):
                reason = "rate_limited_scheduler"
                attempts.append({"provider": name, "ok": False, "reason": reason, "skipped": True})
                last_error = reason
                self.failover_history.append({
                    "at": int(now), "symbol": sym, "timeframe": tf, "provider": name,
                    "event": "skipped", "reason": reason,
                })
                continue

            succeeded = None
            for attempt in range(self.retry_attempts):
                started = self.now_fn() if now is None else now
                try:
                    if limiter is not None:
                        limiter.record_call(now)
                    raw = adapter.fetch(sym, tf, limit=limit)
                    bars, completeness = validate_ohlc(raw, tf)
                    if not bars:
                        raise ProviderError("no valid OHLC candles after validation")
                    state, freshness, latest = classify_state(bars, tf, adapter.kind, now)
                    if state == "STALE" and not allow_stale:
                        raise ProviderError(
                            f"stale candles (last bar age {freshness}s); stale data is not substituted"
                        )
                    if state == "MISSING":
                        raise ProviderError("missing candles")
                    latency_ms = max(0, int((self.now_fn() - started) * 1000))
                    result = {
                        "symbol": sym, "timeframe": tf, "source": name,
                        "state": state, "freshness_s": freshness,
                        "latest_candle_ts": latest,
                    }
                    prev = self.series_source.get(f"{sym}|{tf}")
                    source_changed = bool(prev and prev != name)
                    if source_changed:
                        self.source_changes.append({
                            "at": int(now), "symbol": sym, "timeframe": tf,
                            "from": prev, "to": name,
                        })
                    self.series_source[f"{sym}|{tf}"] = name
                    self._record_success(name, result, now, latency_ms, completeness)
                    attempts.append({"provider": name, "ok": True, "state": state,
                                     "latency_ms": latency_ms})
                    succeeded = FetchResult(
                        symbol=sym, timeframe=tf, candles=bars, source=name,
                        state=state, freshness_s=freshness, latest_candle_ts=latest,
                        cached=False, attempts=attempts, source_changed=source_changed,
                        previous_source=prev if source_changed else None,
                    )
                    break
                except UnsupportedRequest as exc:
                    last_error = str(exc)
                    attempts.append({"provider": name, "ok": False, "reason": last_error, "skipped": True})
                    # Unsupported is not a provider outage: no breaker failure.
                    break
                except ProviderError as exc:
                    last_error = str(exc)
                    if exc.auth:
                        stat["auth_status"] = "rejected"
                        adapter._auth_rejected = True
                    self._record_failure(name, last_error, now)
                    retryable = exc.retryable and attempt + 1 < self.retry_attempts
                    if retryable:
                        delay = backoff_delay(attempt, self.base_delay, self.cap_delay)
                        if exc.retry_after:
                            delay = min(self.cap_delay, max(delay, float(exc.retry_after)))
                        self.sleep_fn(delay)
                        continue
                    attempts.append({"provider": name, "ok": False, "reason": last_error})
                    break
                except Exception as exc:  # noqa: BLE001 - never leak secrets via repr
                    last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                    self._record_failure(name, last_error, now)
                    attempts.append({"provider": name, "ok": False, "reason": last_error})
                    break
            if succeeded is not None:
                self.cache[cache_key] = {"fetched_at": now, "result": succeeded}
                return succeeded
            self.failover_history.append({
                "at": int(now), "symbol": sym, "timeframe": tf, "provider": name,
                "event": "failed", "reason": last_error,
            })

        raise AllProvidersFailed(
            f"all providers failed for {sym} {tf}: {last_error or 'provider error'}", attempts
        )

    def fetch_historical(self, symbol, timeframe, *, limit=300, now=None, allow_stale=True):
        """Historical/backtesting fetch. Dukascopy is valid here, never live."""
        return self.fetch(symbol, timeframe, mode="historical", limit=limit,
                          now=now, allow_stale=allow_stale, force_refresh=True)

    def probe(self, provider_name, symbol, timeframe, now=None):
        """Directly probe one adapter; returns a structured result, no raise."""
        adapter = self.adapters.get(provider_name)
        if adapter is None:
            return {"provider": provider_name, "ok": False, "state": "PROVIDER_ERROR",
                    "error": "unknown provider"}
        now = self.now_fn() if now is None else float(now)
        started = self.now_fn()
        stat = self.stats[provider_name]
        stat["auth_status"] = adapter.auth_status()
        if adapter.macro_reference_only:
            return {"provider": provider_name, "ok": False, "state": "MISSING",
                    "macro_reference_only": True,
                    "error": "macro reference only; not an OHLC candle feed"}
        if not adapter.supports(symbol, timeframe):
            return {"provider": provider_name, "ok": False, "state": "MISSING",
                    "error": "unsupported symbol/timeframe"}
        if adapter.requires_auth and stat["auth_status"] != "configured":
            self._record_failure(provider_name, "authentication not configured", now, "PROVIDER_ERROR")
            return {"provider": provider_name, "ok": False, "state": "PROVIDER_ERROR",
                    "auth_status": stat["auth_status"], "error": "authentication not configured"}
        try:
            raw = adapter.fetch(normalize_symbol(symbol), normalize_timeframe(timeframe))
            bars, completeness = validate_ohlc(raw, timeframe)
            if not bars:
                raise ProviderError("no valid OHLC candles after validation")
            state, freshness, latest = classify_state(bars, normalize_timeframe(timeframe), adapter.kind, now)
            latency_ms = max(0, int((self.now_fn() - started) * 1000))
            self._record_success(provider_name, {
                "state": state, "latest_candle_ts": latest, "freshness_s": freshness,
            }, now, latency_ms, completeness)
            return {
                "provider": provider_name, "ok": state in ("REALTIME", "DELAYED", "HISTORICAL"),
                "state": state, "freshness_s": freshness, "latest_candle_ts": latest,
                "latency_ms": latency_ms, "completeness": completeness,
                "bars": len(bars), "auth_status": stat["auth_status"],
            }
        except ProviderError as exc:
            if exc.auth:
                stat["auth_status"] = "rejected"
                adapter._auth_rejected = True
            self._record_failure(provider_name, str(exc), now)
            return {"provider": provider_name, "ok": False, "state": "PROVIDER_ERROR",
                    "error": str(exc)[:200], "auth_status": stat["auth_status"]}
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {str(exc)[:160]}"
            self._record_failure(provider_name, message, now)
            return {"provider": provider_name, "ok": False, "state": "PROVIDER_ERROR", "error": message}

    def health(self, now=None):
        """Full provider health snapshot. Health requires real validated data."""
        now = self.now_fn() if now is None else float(now)
        out = {}
        for name, adapter in self.adapters.items():
            stat = self.stats[name]
            limiter = self.limiters.get(name)
            rate = limiter.status(now) if limiter is not None else {
                "per_minute": None, "per_day": None, "exhausted": False,
            }
            healthy = (stat["state"] in ("REALTIME", "DELAYED", "HISTORICAL")
                       and stat["last_error"] is None and stat["latest_candle_ts"] is not None)
            out[name] = {
                **adapter.metadata(),
                "auth_status": adapter.auth_status(),
                "state": stat["state"],
                "status": stat["state"],
                "healthy": bool(healthy),
                "latest_candle_ts": stat["latest_candle_ts"],
                "freshness_s": stat["freshness_s"],
                "latency_ms": stat["latency_ms"],
                "rate_limit": rate,
                "consecutive_failures": stat["consecutive_failures"],
                "last_success_at": stat["last_success_at"],
                "last_error": stat["last_error"],
                "candle_completeness": stat["completeness"],
                "circuit_breaker": self.breakers[name].as_dict(),
            }
        return out

    def report(self, now=None):
        now = self.now_fn() if now is None else float(now)
        return {
            "generated_at": int(now),
            "providers": self.health(now),
            "active_sources": dict(self.series_source),
            "source_changes": list(self.source_changes),
            "failover_history": list(self.failover_history)[-100:],
            "priority": self.priority,
            "note": ("Provider health requires validated, non-empty and fresh-enough "
                     "candles. HTTP 200 alone is not health. Candles from different "
                     "providers are never merged into one series."),
        }


def default_adapters():
    return [
        TwelveDataAdapter(), DukascopyAdapter(), AlphaVantageAdapter(),
        YahooAdapter(), StooqAdapter(), BinanceAdapter(), CoinGeckoAdapter(),
        CnbcAdapter(), OandaPracticeAdapter(), FredAdapter(),
    ]


def write_report(path, report):
    import pathlib
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=False), encoding="utf-8")
    tmp.replace(target)
    return target


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Probe ICC market-data providers (read-only).")
    parser.add_argument("--symbols", default="XAUUSD")
    parser.add_argument("--timeframes", default="M1,M5,M15,M30,H1,H4,D1")
    parser.add_argument("--providers", default="")
    parser.add_argument("--mode", default="live", choices=["live", "historical", "diagnostic"])
    parser.add_argument("--out", default="")
    parser.add_argument("--no-retry", action="store_true")
    args = parser.parse_args(argv)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
    registry = ProviderRegistry(retry_attempts=1 if args.no_retry else 3)
    providers = [p.strip() for p in args.providers.split(",") if p.strip()] or None
    results = []
    for symbol in symbols:
        for tf in timeframes:
            if providers:
                for name in providers:
                    result = registry.probe(name, symbol, tf)
                    results.append({"symbol": normalize_symbol(symbol), "timeframe": normalize_timeframe(tf), **result})
            else:
                try:
                    fetched = registry.fetch(symbol, tf, mode=args.mode, allow_stale=(args.mode != "live"))
                    results.append({"symbol": fetched.symbol, "timeframe": fetched.timeframe,
                                    "ok": True, **fetched.as_dict()})
                except AllProvidersFailed as exc:
                    results.append({"symbol": normalize_symbol(symbol), "timeframe": normalize_timeframe(tf),
                                    "ok": False, "state": "PROVIDER_ERROR", "error": str(exc),
                                    "attempts": exc.attempts})
    report = registry.report()
    report["probe_results"] = results
    text = json.dumps(report, indent=2)
    if args.out:
        write_report(args.out, report)
    print(text)


if __name__ == "__main__":
    main()
