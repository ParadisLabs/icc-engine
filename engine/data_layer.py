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
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode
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
_SOURCE_BY_KEY = {}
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
_MIN_REQUEST_GAP_S = 1.2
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
            # Honour each series' own TTL. A six-hour-old 15m series is stale
            # on arrival and the firewall would reject it, which used to lose
            # a symbol that a fresh request could have served.
            interval = key.split("|")[1] if "|" in key else "1d"
            if now - fetched_at > _ttl_for(interval):
                continue
            candles = [tuple(float(x) for x in row) for row in entry["c"]]
            if not candles:
                continue
            # A recently written cache entry can still hold bars that the
            # provider itself served late (a closed market, a partial feed).
            # Replaying those wastes the scan: the firewall rejects them as
            # stale and the symbol is lost although a fresh request could have
            # worked. Expire the entry instead.
            step = _INTERVAL_SECONDS.get(interval, 900)
            max_age = 3 * 86400 if interval == "1d" else max(step * 3, 600)
            if now - float(candles[-1][0]) > max_age:
                continue
            _cache[key] = (fetched_at, candles)
            if entry.get("source"):
                _SOURCE_BY_KEY[key] = str(entry["source"])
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
            key: {"t": round(value[0], 3), "c": [list(row) for row in value[1]],
            "source": _SOURCE_BY_KEY.get(key)}
            for key, value in fresh.items()
        }
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(_CACHE_FILE)
    except Exception:  # noqa: BLE001 — a cache write must never fail a scan
        pass


def _polite_gap():
    """Keep consecutive provider requests apart instead of bursting them.

    Yahoo rate-limits the shared GitHub runner IPs by request rate, not by
    symbol. A longer gap with jitter costs a few seconds per scan and is the
    difference between one 429 poisoning every later symbol and a full scan.
    """
    global _last_request_at
    wait = _MIN_REQUEST_GAP_S - (time.time() - _last_request_at)
    if wait > 0:
        time.sleep(wait + random.uniform(0.0, 0.35))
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
# Yahoo's limiter usually clears within seconds. A shorter cooldown with the
# bounded wait in fetch_candles lets the same scan recover instead of losing
# every remaining symbol to one burst.
_YAHOO_COOLDOWN_SECONDS = 20
_YAHOO_COOLDOWN_UNTIL = 0.0


def _tracked(name, fn):
    s = _stats.setdefault(name, {
        "ok": 0, "failed": 0, "lastLatencyMs": None, "lastError": None,
        "lastOkAt": None, "consecutiveFailures": 0,
    })
    t0 = time.time()
    try:
        out = fn()
        s["ok"] += 1
        s["lastLatencyMs"] = int((time.time() - t0) * 1000)
        s["lastOkAt"] = int(time.time())
        s["consecutiveFailures"] = 0
        return out
    except Exception as e:
        s["failed"] += 1
        s["lastError"] = str(e)[:300]
        s["consecutiveFailures"] += 1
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
# CNBC's public chart endpoint is keyless and works from GitHub's hosted
# runners, where Yahoo rate-limits the shared IP and Jina Reader blocks
# anonymous cloud requests. Its cash-index/continuous-futures symbols cover
# every non-crypto instrument in config.SYMBOLS.
_CNBC_SYMBOLS = {
    "GC=F": "@GC.1",
    "MGC=F": "@GC.1",
    "GBPUSD=X": "GBP=",
    "^DJI": ".DJI",
    "YM=F": ".DJI",
    "NQ=F": ".NDX",
    "CL=F": "@CL.1",
}
# Cash indices stop printing intraday outside regular hours, but their ETFs
# trade premarket/after-hours. Used only after the index, futures proxy and
# primary CNBC symbol are unavailable or stale.
_CNBC_ETF_PROXIES = {"^DJI": "DIA", "YM=F": "DIA", "NQ=F": "QQQ"}


def _cnbc_rows(payload):
    """Parse CNBC priceBars into normalized (ts, o, h, l, c) rows."""
    try:
        j = json.loads(payload)
        rows = (j.get("barData") or {}).get("priceBars") or []
    except (ValueError, TypeError, AttributeError) as e:
        raise RuntimeError(f"cnbc: invalid chart payload: {e}") from e
    out = []
    for row in rows:
        try:
            ts = float(row["tradeTimeinMills"]) / 1000.0
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        if min(o, h, l, c) <= 0 or h < l:
            continue
        out.append((ts, o, h, l, c))
    if not out:
        raise RuntimeError("cnbc: no usable candles")
    return sorted(out, key=lambda x: x[0])


def _cnbc_resample(rows, interval):
    """Aggregate CNBC 5-minute bars into the requested intraday interval."""
    if interval == "1d":
        return rows
    step = int(_INTERVAL_SECONDS.get(interval, 0))
    if not step:
        raise RuntimeError(f"cnbc: unsupported interval {interval}")
    agg = []
    for ts, o, h, l, c in rows:
        bucket = float(int(ts // step) * step)
        if agg and agg[-1][0] == bucket:
            _, po, ph, pl, _ = agg[-1]
            agg[-1] = (bucket, po, max(ph, h), min(pl, l), c)
        else:
            agg.append((bucket, o, h, l, c))
    return agg


def _cnbc_history_symbol(symbol, interval):
    chart_range = "1M" if interval == "1d" else "5D"
    url = (f"https://ts-api.cnbc.com/harmony/app/charts/{chart_range}.json"
           f"?symbol={quote(symbol, safe='')}&offers=false")
    payload = _http(url, timeout=20)
    rows = _cnbc_rows(payload)
    out = _cnbc_resample(rows, interval)
    if not out:
        raise RuntimeError(f"cnbc: no candles for {symbol}")
    return out


def cnbc_history(code, interval, rng):
    """Keyless fallback for non-crypto symbols via CNBC's chart API.

    1d uses CNBC's daily (1M range) bars. 15m/60m use CNBC's 5-day 5-minute
    bars and aggregate them into aligned buckets. No synthetic bars are made;
    stale/closed-market series are rejected by the same fetch validation.
    """
    symbol = _CNBC_SYMBOLS.get(code)
    if not symbol:
        raise RuntimeError(f"cnbc: symbol not mapped: {code}")
    return _cnbc_history_symbol(symbol, interval)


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
    """Daily candles only — Stooq has no intraday free feed.

    Stooq now answers automated clients with a JavaScript proof-of-work
    challenge instead of CSV. That is a provider block, not an empty market,
    so it is named as such and the health gate can report BLOCKED.
    """
    url = f"https://stooq.com/q/d/l/?s={_stooq_symbol(yahoo_code)}&i=d"
    text = _http(url)
    if "__verify" in text or text.lstrip().startswith("<!DOCTYPE"):
        raise RuntimeError("stooq: bot challenge — provider blocks automated access")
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


# ---------------------------------------------------------------- Twelve Data (optional key)
# A second keyed source for the non-crypto symbols Yahoo rate-limits. It is
# optional: when TWELVEDATA_API_KEY is absent every request fails closed and
# the provider chain moves on. Free tier is 8 requests/minute and 800/day, so
# it is never used for every symbol in one scan (see fetch_candles).
_TWELVEDATA_SYMBOLS = {
    "GC=F": "XAU/USD",
    "GBPUSD=X": "GBP/USD",
    "BTC-USD": "BTC/USD",
}
_TWELVEDATA_INTERVALS = {"15m": "15min", "60m": "1h", "1h": "1h", "1d": "1day"}
_TWELVEDATA_MAX_CALLS_PER_SCAN = 4
_TWELVEDATA_CALLS = 0
_TWELVEDATA_AUTH_FAILED = False


def twelvedata_history(yahoo_code, interval, rng):
    """Read OHLC from Twelve Data for the mapped symbols only."""
    global _TWELVEDATA_CALLS, _TWELVEDATA_AUTH_FAILED
    symbol = _TWELVEDATA_SYMBOLS.get(yahoo_code)
    if not symbol:
        raise RuntimeError("twelvedata: symbol is not mapped")
    # The organization secret exists as TWELVEDATA_API; TWELVEDATA_API_KEY is
    # kept as an accepted alias so existing repository secrets keep working.
    key = (os.environ.get("TWELVEDATA_API_KEY", "").strip()
           or os.environ.get("TWELVEDATA_API", "").strip())
    if not key:
        raise RuntimeError("twelvedata: API key is not configured")
    if _TWELVEDATA_AUTH_FAILED:
        raise RuntimeError("twelvedata: API key was rejected; disabled for this scan")
    if _TWELVEDATA_CALLS >= _TWELVEDATA_MAX_CALLS_PER_SCAN:
        raise RuntimeError("twelvedata: per-scan request budget reached")
    tf = _TWELVEDATA_INTERVALS.get(interval)
    if not tf:
        raise RuntimeError(f"twelvedata: unsupported interval {interval}")
    params = urlencode({
        "symbol": symbol, "interval": tf, "outputsize": 300,
        "timezone": "UTC", "apikey": key,
    })
    payload = json.loads(_http(f"https://api.twelvedata.com/time_series?{params}", timeout=12))
    if isinstance(payload, dict) and payload.get("status") == "error":
        message = str(payload.get("message") or "error")
        if "api_key" in message.lower() or "apikey" in message.lower() or payload.get("code") == 401:
            _TWELVEDATA_AUTH_FAILED = True
        raise RuntimeError(f"twelvedata: {message[:120]}")
    rows = payload.get("values") if isinstance(payload, dict) else None
    if not rows:
        raise RuntimeError(f"twelvedata: no candles for {symbol}")
    _TWELVEDATA_CALLS += 1
    out = []
    # The API returns newest first; the engine needs newest last.
    for row in reversed(rows):
        try:
            stamp = datetime.strptime(str(row["datetime"]), "%Y-%m-%d %H:%M:%S")
            ts = stamp.replace(tzinfo=timezone.utc).timestamp()
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        if not (l <= min(o, c) <= max(o, c) <= h):
            continue
        out.append((ts, o, h, l, c))
    if not out:
        raise RuntimeError(f"twelvedata: no usable candles for {symbol}")
    return out


# ---------------------------------------------------------------- data quality
_INTERVAL_SECONDS = {"15m": 900, "60m": 3600, "1h": 3600, "1d": 86400}


def classify_series(bars, interval, now=None, daily_max_age_s=3 * 86400):
    """Name the state of one candle series: valid, delayed, stale or missing.

    This is reporting only. The decision firewall (risk.validate_bars) still
    fails closed; nothing here can turn a stale series into a usable one.
    """
    now = time.time() if now is None else now
    step = _INTERVAL_SECONDS.get(str(interval), 900)
    if not bars:
        return {"state": "missing", "bars": 0, "error": "no candles returned"}
    try:
        last_ts = float(bars[-1][0])
    except (TypeError, ValueError, IndexError):
        return {"state": "missing", "bars": len(bars), "error": "last bar has no timestamp"}
    age = max(0.0, now - last_ts)
    max_age = daily_max_age_s if str(interval) == "1d" else max(step * 3, 600)
    gaps = 0
    prev = None
    for bar in bars:
        try:
            ts = float(bar[0])
        except (TypeError, ValueError, IndexError):
            continue
        if prev is not None and ts - prev > step * 2.5:
            gaps += 1
        prev = ts
    if age > max_age:
        state = "stale"
    elif age > step * 1.5:
        state = "delayed"
    else:
        state = "valid"
    return {
        "state": state,
        "bars": len(bars),
        "age_s": int(age),
        "last_bar_at": int(last_ts),
        "expected_interval_s": step,
        "gaps": gaps,
    }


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

# Transparent futures proxies for the cash-index/spot-style Yahoo symbols.
# They are used only when the primary series is stale or too short. These are
# not identical instruments: MGC is Micro Gold futures; YM is E-mini Dow futures.
_YAHOO_PROXY_SYMBOLS = {"GC=F": "MGC=F", "^DJI": "YM=F"}


def series_source(code, interval, rng):
    """Provider/instrument used for the last successful fetch of this series."""
    return _SOURCE_BY_KEY.get(f"{code}|{interval}|{rng}")


def _validate_fetch_result(bars, interval, minimum_bars):
    if not isinstance(bars, list) or len(bars) < minimum_bars:
        count = len(bars) if isinstance(bars, list) else 0
        raise RuntimeError(f"provider returned {count} candles; {minimum_bars} required")
    quality = classify_series(bars, interval)
    if quality.get("state") == "stale":
        raise RuntimeError(
            f"provider returned stale candles (last bar age {quality.get('age_s')}s)"
        )
    return bars


def fetch_candles(code, interval, rng, tries=1, minimum_bars=2):
    """Old fetch_chart contract: (code, interval, range) → candles, newest last.

    Fallback chain per OpenTerminal's registry.withFallback():
      intraday: Yahoo → OANDA practice (XAUUSD/GBPUSD, if configured) → CNBC
                → Yahoo futures proxy → CNBC proxy → Binance(crypto) → CoinGecko(crypto)
      daily:    Yahoo → OANDA practice → CNBC → Yahoo futures proxy → CNBC proxy
                → Binance(crypto) → CoinGecko(crypto) → Stooq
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
            try:
                _validate_fetch_result(hit[1], interval, minimum_bars)
                return hit[1]
            except RuntimeError:
                # A short or stale series is not a cache hit. Fetch a fresh
                # provider result rather than replaying it into the risk gate.
                _cache.pop(key, None)
                _SOURCE_BY_KEY.pop(key, None)

    last = None
    crypto = any(s in code.upper() for s in _YAHOO_CODE_TO_BINANCE)
    order = [("yahoo", lambda: yahoo_history(code, interval, rng))]
    if code in _OANDA_SYMBOLS and os.environ.get("OANDA_PRACTICE_TOKEN", "").strip():
        order.append(("oanda_practice", lambda: oanda_practice_history(code, interval, rng)))
    if not crypto:
        # Keyless CNBC route for the non-crypto instruments Yahoo rate-limits
        # on the shared GitHub runner IP. Crypto keeps its direct Binance chain.
        order.append(("cnbc", lambda: cnbc_history(code, interval, rng)))
    proxy = _YAHOO_PROXY_SYMBOLS.get(code)
    if proxy:
        order.append((f"yahoo_proxy:{proxy}", lambda: yahoo_history(proxy, interval, rng)))
        if proxy in _CNBC_SYMBOLS:
            order.append((f"cnbc_proxy:{_CNBC_SYMBOLS[proxy]}", lambda: cnbc_history(proxy, interval, rng)))
    etf_proxy = _CNBC_ETF_PROXIES.get(code)
    if etf_proxy:
        order.append((f"cnbc_etf:{etf_proxy}", lambda: _cnbc_history_symbol(etf_proxy, interval)))
    if crypto:
        # The official Binance data-only mirror supports both intraday and daily
        # klines. It is market data only; no account or order endpoints are used.
        order.append(("binance", lambda: binance_history(code, interval, rng)))
        order.append(("coingecko", lambda: coingecko_history(code, interval, rng)))
    if interval == "1d":
        order.append(("stooq", lambda: stooq_history(code)))
    # Keyed research fallback, only when the operator configured it. It sits
    # last so the free keyless sources are tried first.
    if code in _TWELVEDATA_SYMBOLS and (
        os.environ.get("TWELVEDATA_API_KEY", "").strip()
        or os.environ.get("TWELVEDATA_API", "").strip()
    ):
        order.append(("twelvedata", lambda: twelvedata_history(code, interval, rng)))

    # A Yahoo cooldown that is about to expire is worth waiting out once: the
    # remaining symbols in this scan then still get a chance at fresh bars.
    global _YAHOO_COOLDOWN_UNTIL
    remaining = _YAHOO_COOLDOWN_UNTIL - time.time()
    if 0 < remaining <= 8:
        time.sleep(remaining + 0.5)

    for name, fn in order:
        for attempt in range(tries):
            try:
                _polite_gap()
                out = _tracked(name, fn)
                _validate_fetch_result(out, interval, minimum_bars)
                with _lock:
                    _cache[key] = (time.time(), out)
                    _SOURCE_BY_KEY[key] = name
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
