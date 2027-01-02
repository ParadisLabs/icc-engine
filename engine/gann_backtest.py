"""Chronological out-of-sample research backtest for Gann-assisted setups.

This is research tooling only. It does not place orders, does not tune
production thresholds and makes no profitability claim from a small or
synthetic sample. The baseline approximates the existing ICC independent
confirmation (trend, volatility, momentum, support/resistance); the
Gann-assisted arm adds the confirmed-swing Square of 9 angle filter.

Entry fills use the next bar's open plus half spread and slip. Stop/target
management uses subsequent bar highs/lows with the stop checked first when
both levels trade inside one bar. Costs are in price units per side, so they
are included in the R result instead of being reported separately.
"""

from __future__ import annotations

import datetime as _dt
import math

import gann

MIN_TRADES_FOR_CLAIM = 100


def _ema(values, period):
    if not values:
        return None
    k = 2.0 / (period + 1.0)
    prev = values[0]
    for value in values[1:]:
        prev = value * k + prev * (1.0 - k)
    return prev


def _rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _atr_value(bars, period=14):
    series = gann.atr_series(bars, period)
    return series[-1] if series else None


def icc_independent_context(bars):
    """Approximate the existing ICC confirmation dimensions from closed bars."""
    closes = [b[4] for b in bars]
    if len(closes) < 50:
        return None
    ema_fast = _ema(closes[-40:], 10)
    ema_slow = _ema(closes, 30)
    if ema_fast is None or ema_slow is None:
        return None
    rsi = _rsi(closes[-60:], 14)
    atr = _atr_value(bars[-60:], 14)
    close = closes[-1]
    window = bars[-20:]
    hi = max(b[2] for b in window)
    lo = min(b[3] for b in window)
    mid = (hi + lo) / 2.0 + (lo - hi) * 0.05
    trend_up = ema_fast > ema_slow
    volatility_ok = bool(atr and close > 0 and 0.0002 <= (atr / close) <= 0.05)
    momentum_up = rsi > 52.0
    momentum_down = rsi < 48.0
    near_support = (close - lo) < (hi - close)
    near_resistance = (hi - close) < (close - lo)
    return {
        "direction": "BUY" if trend_up else "SELL",
        "bull": {
            "trend": trend_up,
            "volatility": volatility_ok,
            "momentum": momentum_up,
            "support_resistance": near_support and close >= mid * 0.999,
        },
        "bear": {
            "trend": not trend_up,
            "volatility": volatility_ok,
            "momentum": momentum_down,
            "support_resistance": near_resistance and close <= mid * 1.001,
        },
        "rsi": rsi,
        "atr": atr,
    }


def _cost_fill(price, side, half_cost, entering):
    if side == "BUY":
        return price + half_cost if entering else price - half_cost
    return price - half_cost if entering else price + half_cost


def _next_target(side, analysis):
    """Use the explicit equation-consistent reference levels for research."""
    ref = (analysis.get("projected_levels") or {}).get("angle_equation_reference") or {}
    levels = ref.get(side.lower()) or []
    price = analysis.get("current_price")
    valid = [item for item in levels if item.get("valid") and item.get("price") is not None]
    if side == "BUY":
        valid = [item for item in valid if item["price"] > price]
    else:
        valid = [item for item in valid if item["price"] < price]
    if not valid:
        return None
    return min(valid, key=lambda item: abs(item["price"] - price))["price"]


def _simulate_trades(candles, start_index, *, use_gann, params):
    spread = params["spread"]
    slippage = params["slippage"]
    commission = params["commission_per_trade"]
    half_cost = spread / 2.0 + slippage + commission / 2.0
    max_hold = params["max_hold_bars"]
    min_angle = params["gann_min_angle"]
    trades = []
    i = max(start_index, 60)
    n = len(candles)
    while i < n - 2:
        history = candles[:i + 1]
        ctx = icc_independent_context(history)
        if ctx is None:
            i += 1
            continue
        side = ctx["direction"]
        flags = ctx["bull"] if side == "BUY" else ctx["bear"]
        base_confirm = all(flags.values())
        if not base_confirm:
            i += 1
            continue
        analysis = gann.analyze(history, symbol=params["symbol"], timeframe=params["timeframe"],
                                provider="backtest", data_state="DELAYED",
                                left=params["left"], right=params["right"],
                                atr_period=params["atr_period"],
                                min_prominence_atr=params["min_prominence_atr"],
                                min_separation=params["min_separation"])
        if use_gann:
            high = (analysis.get("swings") or {}).get("high")
            low = (analysis.get("swings") or {}).get("low")
            if not high or not low or analysis["confirmation_status"] != "confirmed":
                i += 1
                continue
            key = "buy" if side == "BUY" else "sell"
            angle = (analysis.get("angle") or {}).get(key) or {}
            if not angle.get("valid") or angle.get("value") is None:
                i += 1
                continue
            if angle["value"] < min_angle:
                i += 1
                continue
        swing_low = (analysis.get("swings") or {}).get("low")
        swing_high = (analysis.get("swings") or {}).get("high")
        if side == "BUY" and (not swing_low or swing_low["price"] >= history[-1][4]):
            i += 1
            continue
        if side == "SELL" and (not swing_high or swing_high["price"] <= history[-1][4]):
            i += 1
            continue
        target = _next_target(side, analysis)
        if target is None:
            i += 1
            continue
        entry_bar = candles[i + 1]
        entry = _cost_fill(entry_bar[1], side, half_cost, entering=True)
        stop = (swing_low["price"] - params["stop_buffer_atr"] * (ctx["atr"] or 0)) if side == "BUY" else (
            swing_high["price"] + params["stop_buffer_atr"] * (ctx["atr"] or 0))
        risk = abs(entry - stop)
        reward = abs(target - entry)
        if risk <= 0 or reward <= 0:
            i += 1
            continue
        exit_price = None
        exit_index = None
        for j in range(i + 2, min(n, i + 2 + max_hold)):
            bar = candles[j]
            high_p, low_p = bar[2], bar[3]
            if side == "BUY":
                if low_p <= stop:
                    exit_price, exit_index = stop, j
                    break
                if high_p >= target:
                    exit_price, exit_index = target, j
                    break
            else:
                if high_p >= stop:
                    exit_price, exit_index = stop, j
                    break
                if low_p <= target:
                    exit_price, exit_index = target, j
                    break
        if exit_price is None:
            exit_index = min(n - 1, i + 1 + max_hold)
            exit_price = candles[exit_index][4]
        exit_fill = _cost_fill(exit_price, side, half_cost, entering=False)
        pnl = (exit_fill - entry) if side == "BUY" else (entry - exit_fill)
        r_multiple = pnl / risk
        trades.append({
            "entry_index": i + 1,
            "entry_ts": entry_bar[0],
            "exit_ts": candles[exit_index][0],
            "side": side,
            "entry": round(entry, 6),
            "stop": round(stop, 6),
            "target": round(target, 6),
            "exit": round(exit_fill, 6),
            "r_multiple": round(r_multiple, 4),
            "bars_held": exit_index - (i + 1),
            "gann_angle": ((analysis.get("angle") or {}).get("buy" if side == "BUY" else "sell") or {}).get("value"),
        })
        i = exit_index + 1
    return trades


def metrics(trades):
    count = len(trades)
    if not count:
        return {
            "trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "total_r": 0.0,
            "avg_r": 0.0, "profit_factor": 0.0, "max_drawdown_r": 0.0, "expectancy_r": 0.0,
        }
    rs = [t["r_multiple"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / count, 4),
        "total_r": round(sum(rs), 4),
        "avg_r": round(sum(rs) / count, 4),
        "expectancy_r": round(sum(rs) / count, 4),
        "profit_factor": round(gross_win / gross_loss, 4) if gross_loss > 0 else None,
        "max_drawdown_r": round(max_dd, 4),
    }


def run_backtest(candles, *, symbol="XAUUSD", timeframe="M15", split=0.6,
                 left=2, right=2, atr_period=14, min_prominence_atr=0.5,
                 min_separation=3, spread=0.30, slippage=0.05,
                 commission_per_trade=0.0, stop_buffer_atr=0.2,
                 max_hold_bars=20, gann_min_angle=45.0,
                 synthetic=False, min_trades_for_claim=MIN_TRADES_FOR_CLAIM):
    """Compare baseline vs Gann-assisted setups on the out-of-sample window."""
    bars = [tuple(float(x) for x in bar[:5]) for bar in (candles or [])]
    if len(bars) < 120:
        raise ValueError("at least 120 candles are required for a walk-forward test")
    split_index = max(60, min(len(bars) - 2, int(len(bars) * float(split))))
    params = {
        "symbol": symbol, "timeframe": timeframe, "left": left, "right": right,
        "atr_period": atr_period, "min_prominence_atr": min_prominence_atr,
        "min_separation": min_separation, "spread": spread, "slippage": slippage,
        "commission_per_trade": commission_per_trade, "stop_buffer_atr": stop_buffer_atr,
        "max_hold_bars": max_hold_bars, "gann_min_angle": gann_min_angle,
    }
    baseline = metrics(_simulate_trades(bars, split_index, use_gann=False, params=params))
    gann_assisted = metrics(_simulate_trades(bars, split_index, use_gann=True, params=params))
    delta = {
        "trades": gann_assisted["trades"] - baseline["trades"],
        "total_r": round(gann_assisted["total_r"] - baseline["total_r"], 4),
        "avg_r": round(gann_assisted["avg_r"] - baseline["avg_r"], 4),
        "win_rate": round(gann_assisted["win_rate"] - baseline["win_rate"], 4),
    }
    def ts(i):
        return _dt.datetime.fromtimestamp(bars[i][0], _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    evidence = "insufficient"
    reasons = []
    if synthetic:
        reasons.append("synthetic fixture data cannot support a profitability claim")
    if gann_assisted["trades"] < min_trades_for_claim:
        reasons.append(f"Gann-assisted sample has {gann_assisted['trades']} trades (< {min_trades_for_claim})")
    if not reasons:
        evidence = "out_of_sample_sample_only"
    return {
        "symbol": symbol, "timeframe": timeframe, "mode": "research_shadow_paper",
        "synthetic": bool(synthetic),
        "candles_total": len(bars),
        "out_of_sample": {
            "split_index": split_index,
            "from": ts(split_index), "to": ts(len(bars) - 1),
            "bars": len(bars) - split_index,
            "chronological": True,
            "no_lookahead": "each bar uses only candles up to that bar; the last `right` bars cannot confirm a pivot",
        },
        "costs": {
            "spread_price_units_per_side": spread / 2.0,
            "slippage_price_units_per_side": slippage,
            "commission_per_trade": commission_per_trade,
            "note": "costs are applied to fills and are included in R",
        },
        "params": params,
        "baseline": baseline,
        "gann_assisted": gann_assisted,
        "delta": delta,
        "evidence_strength": evidence,
        "profitability_claim": False if evidence == "insufficient" else None,
        "claim_notes": reasons + [
            "Baseline approximates existing ICC independent confirmation; it is not the production memory engine.",
            "Results are research records, not a promise of future performance.",
        ],
    }
