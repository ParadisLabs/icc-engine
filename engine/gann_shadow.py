"""Write the Gann analysis and shadow-signal snapshots for OpsHub.

Sources:
  * --from-cache reads the existing engine cache data/cache/candles.json, so
    the automatic scan adds no provider requests.
  * --fetch reads through the unified provider registry (research only).

Nothing here executes or routes a trade. Shadow actions appear only after
independent trend, volatility, momentum and support/resistance confirmation.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

ENGINE_DIR = pathlib.Path(__file__).resolve().parent
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

import gann  # noqa: E402
import gann_backtest  # noqa: E402
import indicators  # noqa: E402
import providers  # noqa: E402

ROOT = ENGINE_DIR.parent
CACHE_FILE = ROOT / "data" / "cache" / "candles.json"
GANN_FILE = ROOT / "data" / "health" / "gann.json"
SHADOW_FILE = ROOT / "data" / "research" / "gann_shadow.json"
BACKTEST_FILE = ROOT / "data" / "research" / "gann_backtest.json"

_INTERVAL_TO_TF = {
    "1m": "M1", "M1": "M1", "5m": "M5", "M5": "M5", "15m": "M15", "M15": "M15",
    "30m": "M30", "M30": "M30", "60m": "H1", "1h": "H1", "H1": "H1",
    "4h": "H4", "H4": "H4", "1d": "D1", "D1": "D1",
}
_CACHE_SYMBOL = {"GC=F": "XAUUSD", "XAUUSD": "XAUUSD", "XAU/USD": "XAUUSD"}


def _load_cache():
    """Return {symbol: {timeframe: {candles, source, fetched_at}}} from the cache."""
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for key, entry in (raw or {}).items():
        parts = str(key).split("|")
        if len(parts) < 2:
            continue
        symbol = _CACHE_SYMBOL.get(parts[0].upper()) or _CACHE_SYMBOL.get(parts[0])
        tf = _INTERVAL_TO_TF.get(parts[1])
        if not symbol or not tf:
            continue
        try:
            candles = [tuple(float(x) for x in row[:5]) for row in entry.get("c", [])]
            fetched_at = float(entry.get("t", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if not candles:
            continue
        current = out.setdefault(symbol, {}).get(tf)
        if current is None or fetched_at > current["fetched_at"]:
            out[symbol][tf] = {
                "candles": sorted(candles, key=lambda r: r[0]),
                "source": str(entry.get("source") or "cache"),
                "fetched_at": fetched_at,
            }
    return out


def _independent_context(candles, direction_bias):
    """Existing ICC indicator logic, used only as an independent check."""
    closes = [b[4] for b in candles]
    if len(closes) < 50:
        return None
    ema_fast = indicators.ema(closes, 10)
    ema_slow = indicators.ema(closes, 30)
    rsi = indicators.rsi(closes, 14)
    macd_line, _signal, hist = indicators.macd(closes)
    atr_vals = gann.atr_series(candles, 14)
    atr = atr_vals[-1] if atr_vals else None
    close = closes[-1]
    window = candles[-20:]
    hi = max(b[2] for b in window)
    lo = min(b[3] for b in window)
    trend_up = ema_fast > ema_slow
    volatility_ok = bool(atr and close > 0 and 0.0002 <= atr / close <= 0.05)
    momentum_up = rsi > 52.0 and hist >= 0
    momentum_down = rsi < 48.0 and hist <= 0
    near_support = (close - lo) < (hi - close)
    near_resistance = (hi - close) < (close - lo)
    if direction_bias == "up":
        return {
            "trend": {"agree": trend_up, "detail": f"EMA10 {ema_fast:.4f} vs EMA30 {ema_slow:.4f}"},
            "volatility": {"agree": volatility_ok, "detail": f"ATR/price {((atr or 0) / close):.5f}"},
            "momentum": {"agree": momentum_up, "detail": f"RSI {rsi:.1f}, MACD histogram {hist:.4f}"},
            "support_resistance": {"agree": near_support, "detail": "price nearer 20-bar low than high"},
        }
    return {
        "trend": {"agree": not trend_up, "detail": f"EMA10 {ema_fast:.4f} vs EMA30 {ema_slow:.4f}"},
        "volatility": {"agree": volatility_ok, "detail": f"ATR/price {((atr or 0) / close):.5f}"},
        "momentum": {"agree": momentum_down, "detail": f"RSI {rsi:.1f}, MACD histogram {hist:.4f}"},
        "support_resistance": {"agree": near_resistance, "detail": "price nearer 20-bar high than low"},
    }


def _state_for(candles, timeframe, now):
    state, freshness, latest = providers.classify_state(candles, timeframe, "delayed", now)
    return state, freshness, latest


def _analysis_record(symbol, timeframe, entry, now, left, right, atr_period, min_prominence_atr, min_separation):
    candles = entry["candles"]
    state, freshness, latest = _state_for(candles, timeframe, now)
    analysis = gann.analyze(
        candles, symbol=symbol, timeframe=timeframe, provider=entry["source"],
        data_state=state, freshness_s=freshness, latest_candle_ts=latest,
        left=left, right=right, atr_period=atr_period,
        min_prominence_atr=min_prominence_atr, min_separation=min_separation, now=now,
    )
    context = None
    if analysis.get("direction_bias") in ("up", "down"):
        context = _independent_context(candles, analysis["direction_bias"])
    signal = gann.confirm_with_icc(analysis, context or {})
    analysis["independent_confirmation"] = signal
    return analysis


def build_snapshot(*, symbol="XAUUSD", timeframes=None, use_cache=True,
                   provider_mode="live", left=2, right=2, atr_period=14,
                   min_prominence_atr=0.5, min_separation=3, now=None,
                   backtest=False, spread=0.30, slippage=0.05, limit=300):
    now = time.time() if now is None else float(now)
    timeframes = [gann.normalize_timeframe(t) for t in (timeframes or ["M15", "H1", "H4", "D1"])]
    series = {}
    if use_cache:
        cache = _load_cache().get(providers.normalize_symbol(symbol), {})
        for tf in timeframes:
            if tf in cache:
                series[tf] = cache[tf]
    if not series:
        registry = providers.ProviderRegistry()
        for tf in timeframes:
            try:
                result = registry.fetch(symbol, tf, mode=provider_mode, limit=limit,
                                        allow_stale=(provider_mode != "live"))
                series[tf] = {"candles": result.candles, "source": result.source,
                              "fetched_at": now}
            except providers.AllProvidersFailed:
                continue
    analyses = {}
    shadow_signals = []
    for tf in timeframes:
        entry = series.get(tf)
        if not entry:
            continue
        analysis = _analysis_record(symbol, tf, entry, now, left, right, atr_period,
                                    min_prominence_atr, min_separation)
        analyses[tf] = analysis
        shadow_signals.append({
            "symbol": symbol, "timeframe": tf, "at": int(now),
            "action": analysis["independent_confirmation"]["action"],
            "mode": "shadow", "execution_enabled": False,
            "reason": analysis["independent_confirmation"]["reason"],
        })
    primary_tf = next((tf for tf in ("H1", "M15", "H4", "D1") if tf in analyses), None)
    snapshot = {
        "generated_at": int(now),
        "symbol": providers.normalize_symbol(symbol),
        "mode": "research_shadow_paper",
        "execution_enabled": False,
        "detection_timeframes": timeframes,
        "primary_timeframe": primary_tf,
        "analysis": analyses,
        "shadow_signals": shadow_signals,
        "limitations": [
            "Research/shadow only. No live order execution is enabled.",
            "Confirmed pivots only; the last `right` bars cannot create a pivot.",
            "Gann analysis is separate from trading signals and needs independent ICC confirmation.",
            "Supplied projection formulas are implemented literally and direction-validated.",
        ],
    }
    backtest_result = None
    if backtest:
        candidate_tf = primary_tf
        if candidate_tf and len(series.get(candidate_tf, {}).get("candles", [])) >= 120:
            backtest_result = gann_backtest.run_backtest(
                series[candidate_tf]["candles"], symbol=providers.normalize_symbol(symbol),
                timeframe=candidate_tf, spread=spread, slippage=slippage,
                left=left, right=right, atr_period=atr_period,
                min_prominence_atr=min_prominence_atr, min_separation=min_separation,
                synthetic=False,
            )
            backtest_result["source"] = series[candidate_tf]["source"]
    return snapshot, backtest_result


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build ICC Gann shadow snapshot (research only).")
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--timeframes", default="M15,H1,H4,D1")
    parser.add_argument("--from-cache", action="store_true", help="use the engine candle cache (default)")
    parser.add_argument("--fetch", action="store_true", help="fetch instead of using the cache")
    parser.add_argument("--provider-mode", default="live", choices=["live", "historical"])
    parser.add_argument("--out", default=str(GANN_FILE))
    parser.add_argument("--out-shadow", default=str(SHADOW_FILE))
    parser.add_argument("--backtest", action="store_true")
    parser.add_argument("--out-backtest", default=str(BACKTEST_FILE))
    parser.add_argument("--left", type=int, default=2)
    parser.add_argument("--right", type=int, default=2)
    parser.add_argument("--atr-period", type=int, default=14)
    parser.add_argument("--min-prominence-atr", type=float, default=0.5)
    parser.add_argument("--min-separation", type=int, default=3)
    parser.add_argument("--limit", type=int, default=300, help="bars to request per timeframe when fetching")
    args = parser.parse_args(argv)
    snapshot, backtest = build_snapshot(
        symbol=args.symbol,
        timeframes=[t.strip() for t in args.timeframes.split(",") if t.strip()],
        use_cache=not args.fetch, provider_mode=args.provider_mode,
        left=args.left, right=args.right, atr_period=args.atr_period,
        min_prominence_atr=args.min_prominence_atr, min_separation=args.min_separation,
        backtest=args.backtest, limit=args.limit,
    )
    _write(pathlib.Path(args.out), snapshot)
    _write(pathlib.Path(args.out_shadow), {
        "generated_at": snapshot["generated_at"], "mode": snapshot["mode"],
        "execution_enabled": False, "signals": snapshot["shadow_signals"],
    })
    if backtest is not None:
        _write(pathlib.Path(args.out_backtest), backtest)
    summary = {
        "generated_at": snapshot["generated_at"],
        "symbol": snapshot["symbol"],
        "timeframes": sorted(snapshot["analysis"]),
        "shadow_actions": [s["action"] for s in snapshot["shadow_signals"]],
        "backtest": bool(backtest),
    }
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
