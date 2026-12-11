"""data_layer — OpenTerminal-inspired provider chain for the ICC engine.

Ported from ErTasselli/OpenTerminal server/src/providers:
  yahoo.ts   → YahooProvider (v8 chart, UA pool, backoff on 429)
  stooq.ts   → StooqProvider (daily CSV fallback)
  binance.ts → BinanceProvider (klines, crypto fallback)
  fred.ts    → fred_vix / fred_series (VIX + yields, keyless CSV)
  registry.py → with_fallback() + per-provider health stats
Plus a small TTL cache (stale-while-revalidate idea from OpenTerminal cache).

Public contract kept identical to the old engine.fetch_chart:
  candles = fetch_candles(yahoo_code, interval, range)
  → list of (ts, open, high, low, close) tuples, newest last.
"""

import csv
import io
import json
import math
import os
import random
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
import threading
import time
import urllib.request
import urllib.error

# ---------------------------------------------------------------- UA pool
# One UA per process (sticky), like OpenTerminal's yahoo.ts.
UA_POOL = [
    "Mozilla/5.0 (X11; Linux x86_64; rv:141.0) Gecko/20100101 Firefox/141.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7; rv:140.0) Gecko/20100101 Firefox/140.0",
]
UA = random.choice(UA_POOL)

_lock = threading.Lock()

# ---------------------------------------------------------------- cache
# key → (fetched_at, value). Intraday TTL 5 min, daily TTL 6 h.
_cache = {}
_INTRADAY_TTL = 300
_DAILY_TTL = 21600

# A process-local cache dies with the GitHub runner, so every scheduled scan
# re-fetched all 19 symbol/timeframe pairs from Yahoo and tripped its IP rate
# limit. The same cache is mirrored to data/cache/candles.json, which the
# "Commit memory" step already keeps in git, so a later scan reuses fresh data
# instead of asking a provider that may still be cooling down.
_CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "cache" / "candles.json"
_DISK_MAX_KEYS = 240
_disk_loaded = False
_MIN_REQUEST_GAP_S = 0.35
_last_request_at = 0.0


def _ttl_for(interval):
    return _DAILY_TTL if interval == "1d" else _INTRADAY_TTL


def _load_disk_cache():
    """Read the on-disk key → (fetched_at, candles) map once per process."""
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    try:
        raw = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a missing or broken cache is just a cold start
        return
    if not isinstance(raw, dict):
        return
    now = time.time()
    for key, entry in raw.items():
        try:
            fetched_at = float(entry["t"])
            if now - fetched_at > _DAILY_TTL:
                continue
            candles = [tuple(float(x) for x in row) for row in entry["c"]]
            if candles:
                _cache[key] = (fetched_at, candles)
        except Exception:  # noqa: BLE001 — skip one malformed entry, keep the rest
            continue


def _save_disk_cache():
    """Best-effort mirror of the freshest entries. Never blocks a scan."""
    try:
        now = time.time()
        fresh = {k: v for k, v in _cache.items() if now - v[0] <= _DAILY_TTL}
        if len(fresh) > _DISK_MAX_KEYS:
            keep = sorted(fresh.items(), key=lambda kv: kv[1][0], reverse=True)[:_DISK_MAX_KEYS]
            fresh = dict(keep)
        payload = {
            key: {"t": round(value[0], 3), "c": [list(row) for row in value[1]]}
            for key, value in fresh.items()
        }
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(_CACHE_FILE)
    except Exception:  # noqa: BLE001 — a cache write must never fail a scan
        pass


def _polite_gap():
    """Keep consecutive provider requests apart instead of bursting them."""
    global _last_request_at
    wait = _MIN_REQUEST_GAP_S - (time.time() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.time()


def _http(url, timeout=12, tries=1):
    """GET helper with a bounded request count. Returns decoded text."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 — provider errors all become raises below
            last = e
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"http failed {url}: {last}")


# ---------------------------------------------------------------- stats (registry.ts port)
_stats = {}
_YAHOO_COOLDOWN_SECONDS = 60
_YAHOO_COOLDOWN_UNTIL = 0.0


def _tracked(name, fn):
    s = _stats.setdefault(name, {"ok": 0, "failed": 0, "lastLatencyMs": None, "lastError": None})
    t0 = time.time()
    try:
        out = fn()
        s["ok"] += 1
        s["lastLatencyMs"] = int((time.time() - t0) * 1000)
        return out
    except Exception as e:
        s["failed"] += 1
        s["lastError"] = str(e)[:300]
        raise


def provider_stats():
    return dict(_stats)


def with_fallback(attempts):
    """attempts: [(name, callable)] → first success, else last error."""
    last = RuntimeError("no providers configured")
    for name, fn in attempts:
        try:
            return _tracked(name, fn)
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


# ---------------------------------------------------------------- Yahoo (primary)
def yahoo_history(code, interval, rng):
    """Yahoo chart fallback with a process-wide cooldown after HTTP 429.

    query1/query2 mirror the same API. A 429 from one host is therefore treated
    as a provider-wide rate limit instead of multiplying requests across both
    hosts and every symbol in the same scan.
    """
    global _YAHOO_COOLDOWN_UNTIL
    if time.time() < _YAHOO_COOLDOWN_UNTIL:
        raise RuntimeError("yahoo: rate-limit cooldown active after HTTP 429")

    last = None
    payload = None
    for host in ("query1", "query2"):
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{code}"
               f"?interval={interval}&range={rng}")
        try:
            payload = _http(url, tries=1)
            break
        except Exception as e:  # noqa: BLE001
            last = e
            if "429" in str(e):
                _YAHOO_COOLDOWN_UNTIL = time.time() + _YAHOO_COOLDOWN_SECONDS
                break
    if payload is None:
        raise last or RuntimeError("yahoo: no response")

    j = json.loads(payload)
    res = j["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for k, t in enumerate(res.get("timestamp", [])):
        o, h, l, c = q["open"][k], q["high"][k], q["low"][k], q["close"][k]
        if None in (o, h, l, c):
            continue
        out.append((float(t), float(o), float(h), float(l), float(c)))
    if not out:
        raise RuntimeError(f"yahoo: no candles for {code}")
    return out


# ---------------------------------------------------------------- OANDA practice (read-only fallback)
# Every non-crypto symbol the engine watches is mapped to its OANDA CFD code.
# Yahoo rate-limits the shared GitHub runner IPs, so without this mapping a
# scheduled scan could only ever analyse BTC and the 80% coverage gate failed on
# every run. This adapter uses the practice host and the candle GET endpoint
# only; it never reads accounts or calls order/position endpoints. OANDA's
# volume field is intentionally ignored because it counts price updates, not
# traded volume.
_OANDA_SYMBOLS = {
    "GC=F": "XAU_USD",
    "GBPUSD=X": "GBP_USD",
    "^DJI": "US30_USD",
    "NQ=F": "NAS100_USD",
    "CL=F": "WTICO_USD",
}
_OANDA_GRANULARITIES = {"15m": "M15", "60m": "H1", "1h": "H1", "1d": "D"}
_OANDA_COOLDOWN_SECONDS = 300
_OANDA_COOLDOWN_UNTIL = 0.0
_OANDA_AUTH_FAILED = False


def oanda_practice_history(yahoo_code, interval, rng):
    """Read complete OHLC candles from OANDA practice for mapped instruments."""
    global _OANDA_COOLDOWN_UNTIL, _OANDA_AUTH_FAILED
    instrument = _OANDA_SYMBOLS.get(yahoo_code)
    if not instrument:
        raise RuntimeError("oanda: symbol is not mapped")
    token = os.environ.get("OANDA_PRACTICE_TOKEN", "").strip()
    if not token:
        raise RuntimeError("oanda: practice token is not configured")
    if _OANDA_AUTH_FAILED:
        raise RuntimeError("oanda: practice token was rejected; disabled for this scan")
    if time.time() < _OANDA_COOLDOWN_UNTIL:
        raise RuntimeError("oanda: practice rate-limit cooldown active")
    granularity = _OANDA_GRANULARITIES.get(interval)
    if not granularity:
        raise RuntimeError(f"oanda: unsupported interval {interval}")

    count = 365 if interval == "1d" else 500
    query = urlencode({"granularity": granularity, "count": count, "price": "M"})
    url = f"https://api-fxpractice.oanda.com/v3/instruments/{instrument}/candles?{query}"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "ICC-OANDA-Practice-ReadOnly/0.1",
    }, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            _OANDA_AUTH_FAILED = True
            raise RuntimeError("oanda: practice token rejected (HTTP 401)") from exc
        if exc.code == 429:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            try:
                delay = float(retry_after) if retry_after else _OANDA_COOLDOWN_SECONDS
            except (TypeError, ValueError):
                delay = _OANDA_COOLDOWN_SECONDS
            _OANDA_COOLDOWN_UNTIL = time.time() + max(60.0, min(delay, 900.0))
            raise RuntimeError("oanda: practice rate limited (HTTP 429)") from exc
        raise RuntimeError(f"oanda: practice HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("oanda: practice market-data request failed") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list):
        raise RuntimeError("oanda: unexpected candles response")
    out = []
    for row in payload["candles"]:
        if not isinstance(row, dict) or row.get("complete") is not True:
            continue
        mid = row.get("mid")
        if not isinstance(mid, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(row["time"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
            ts = stamp.timestamp()
            o, h, l, c = (float(mid[key]) for key in ("o", "h", "l", "c"))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(ts) or ts <= 0 or not all(math.isfinite(v) for v in (o, h, l, c)):
            continue
        if not (l <= min(o, c) <= max(o, c) <= h):
            continue
        out.append((ts, o, h, l, c))
    if not out:
        raise RuntimeError(f"oanda: no complete candles for {instrument}")
    return out


# ---------------------------------------------------------------- Stooq (daily CSV fallback)
def _stooq_symbol(yahoo_code):
    s = yahoo_code.lower()
    if s.startswith("^") or "=" in s or "." in s or "-" in s:
        return s
    return s + ".us"


def stooq_history(yahoo_code):
    """Daily candles only — Stooq has no intraday free feed."""
    url = f"https://stooq.com/q/d/l/?s={_stooq_symbol(yahoo_code)}&i=d"
    text = _http(url)
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2 or not rows[0] or not rows[0][0].lower().startswith("date"):
        raise RuntimeError("stooq: no data")
    out = []
    for row in rows[1:]:
        if len(row) < 6:
            continue
        date, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
        try:
            ts = time.mktime(time.strptime(date, "%Y-%m-%d"))
            out.append((ts, float(o), float(h), float(l), float(c)))
        except ValueError:
            continue
    if not out:
        raise RuntimeError("stooq: empty parse")
    return out


# ---------------------------------------------------------------- Binance (crypto fallback)
_BINANCE_INTERVALS = {"15m": "15m", "60m": "1h", "1h": "1h", "1d": "1d"}


def binance_history(yahoo_code, interval, rng):
    """Only crypto symbols. Maps Yahoo BTC-USD → BTCUSDT klines."""
    if "BTC" not in yahoo_code.upper() and "ETH" not in yahoo_code.upper():
        raise RuntimeError("binance: symbol not crypto")
    pair = ("BTC" if "BTC" in yahoo_code.upper() else "ETH") + "USDT"
    bi = _BINANCE_INTERVALS.get(interval)
    if not bi:
        raise RuntimeError(f"binance: unsupported interval {interval}")
    # range → limit
    limit = {"5d": 200, "1mo": 300, "3mo": 220, "6mo": 180}.get(rng, 300)
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={pair}&interval={bi}&limit={limit}"
    rows = json.loads(_http(url))
    out = []
    for r in rows:
        out.append((r[0] / 1000.0, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
    if not out:
        raise RuntimeError("binance: empty")
    return out


# ---------------------------------------------------------------- CoinGecko (second crypto source)
_COINGECKO_IDS = {"BTC-USD": "bitcoin", "ETH-USD": "ethereum"}


def coingecko_history(yahoo_code, interval, rng):
    """Keyless public OHLC for the two mapped coins.

    The endpoint returns 4-hour candles for the requested window, which keeps a
    research fallback available when Binance blocks a runner's region and Yahoo
    has rate-limited its IP. No key, no account.
    """
    coin = _COINGECKO_IDS.get(yahoo_code.upper())
    if not coin:
        raise RuntimeError("coingecko: symbol not mapped")
    days = {"5d": 7, "1mo": 30, "3mo": 90, "6mo": 180}.get(rng, 90)
    url = f"https://api.coingecko.com/api/v3/coins/{coin}/ohlc?vs_currency=usd&days={days}"
    rows = json.loads(_http(url))
    out = [
        (r[0] / 1000.0, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        for r in rows
        if isinstance(r, list) and len(r) >= 5
    ]
    if not out:
        raise RuntimeError("coingecko: empty")
    return out


# ---------------------------------------------------------------- FRED (VIX / yields, keyless)
def fred_series(series_id, last_n=60):
    """Port of OpenTerminal fred.ts — public CSV, no API key."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    text = _http(url)
    lines = text.strip().split("\n")[1:]
    points = []
    for line in lines:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        date, raw = parts[0], parts[1].strip()
        try:
            v = float(raw)
        except ValueError:
            continue  # FRED uses "." for missing
        points.append((date, v))
    return points[-last_n:]


def fred_vix():
    pts = fred_series("VIXCLS", 30)
    if not pts:
        raise RuntimeError("fred: no VIX")
    return pts[-1][1]  # (date, value)


# ---------------------------------------------------------------- public fetch
_YAHOO_CODE_TO_BINANCE = ("BTC-USD", "ETH-USD")


def fetch_candles(code, interval, rng, tries=1):
    """Old fetch_chart contract: (code, interval, range) → candles, newest last.

    Fallback chain per OpenTerminal's registry.withFallback():
      intraday: Yahoo → OANDA practice (XAUUSD/GBPUSD, if configured) → Binance(crypto)
                → CoinGecko(crypto)
      daily:    Yahoo → OANDA practice → Binance(crypto) → CoinGecko(crypto) → Stooq
    Yahoo retries are deliberately bounded; after a 429, query1/query2 are
    treated as one rate-limited provider for the remainder of this process.
    Fresh candles are also written to data/cache/candles.json, so a provider
    that is in cooldown does not force a full re-fetch on the next scan.
    """
    key = f"{code}|{interval}|{rng}"
    ttl = _ttl_for(interval)
    _load_disk_cache()
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]

    last = None
    order = [("yahoo", lambda: yahoo_history(code, interval, rng))]
    if code in _OANDA_SYMBOLS and os.environ.get("OANDA_PRACTICE_TOKEN", "").strip():
        order.append(("oanda_practice", lambda: oanda_practice_history(code, interval, rng)))
    if any(s in code.upper() for s in _YAHOO_CODE_TO_BINANCE):
        # The official Binance data-only mirror supports both intraday and daily
        # klines. It is market data only; no account or order endpoints are used.
        order.append(("binance", lambda: binance_history(code, interval, rng)))
        order.append(("coingecko", lambda: coingecko_history(code, interval, rng)))
    if interval == "1d":
        order.append(("stooq", lambda: stooq_history(code)))

    for name, fn in order:
        for attempt in range(tries):
            try:
                _polite_gap()
                out = _tracked(name, fn)
                with _lock:
                    _cache[key] = (time.time(), out)
                _save_disk_cache()
                return out
            except Exception as e:  # noqa: BLE001
                last = e
                if "429" in str(e):
                    time.sleep(2.0 * (attempt + 1))  # rate-limited: back off
                else:
                    break  # non-429 → next provider
        # provider exhausted → next in chain
    raise RuntimeError(f"all providers failed for {code} {interval}: {last}")


# Back-compat alias used by engine/pressure/backfill
fetch_chart = fetch_candles
