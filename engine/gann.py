"""Automatic Gann Square of 9 analysis with confirmed swing detection.

Scope and safety:
  * Research / shadow / paper only. This module never opens, closes or routes
    an order and has no live-execution code path.
  * Only confirmed pivots (left/right bars closed) generate analysis. The last
    `right` bars can never create a pivot, so confirmed pivots do not repaint.
  * The owner-supplied angle formulas and the owner-supplied projected-level
    formulas are implemented literally and separately. Direction and price
    domain are validated; an inconsistent projection is reported, not silently
    replaced by a different convention.
  * Gann analysis is not a trading signal. A shadow signal needs independent
    confirmation from existing ICC trend, volatility, momentum and
    support/resistance logic via `confirm_with_icc`.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import math

ANGLES = (22.5, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 360.0)
_TIMEFRAME_SECONDS = {
    "M1": 60, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H4": 14400, "D1": 86400,
}
_TF_ALIASES = {
    "1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
    "1h": "H1", "60m": "H1", "4h": "H4", "1d": "D1", "1day": "D1",
}


class FormulaError(ValueError):
    """Base validation failure for Gann calculations."""


class FormulaDirectionError(FormulaError):
    """The formula's direction is inconsistent with the supplied anchor."""


class PriceDomainError(FormulaError):
    """Price or angle is outside the mathematically valid domain."""


def normalize_timeframe(timeframe):
    raw = str(timeframe or "").strip()
    if raw.upper() in _TIMEFRAME_SECONDS:
        return raw.upper()
    return _TF_ALIASES.get(raw.lower(), raw)


def _positive(value, name):
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise PriceDomainError(f"{name} must be a number") from exc
    if not math.isfinite(out) or out <= 0:
        raise PriceDomainError(f"{name} must be a positive finite number")
    return out


def validate_angle(angle):
    """Target angles are the supported Square of 9 angles in degrees."""
    try:
        value = float(angle)
    except (TypeError, ValueError) as exc:
        raise PriceDomainError("angle must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise PriceDomainError("angle must be positive")
    if not any(abs(value - supported) < 1e-9 for supported in ANGLES):
        raise PriceDomainError(
            "angle must be one of " + ", ".join(f"{a:g}" for a in ANGLES) + " degrees"
        )
    return value


# ---------------------------------------------------------------------------
# Owner-supplied Gann formulas (implemented literally)
# ---------------------------------------------------------------------------
def buy_angle(price, swing_low):
    """BUY movement from a confirmed swing low: theta = 180*(sqrt(P)-sqrt(L))."""
    p = _positive(price, "price")
    low = _positive(swing_low, "swing_low")
    if p < low:
        raise FormulaDirectionError("price is below the confirmed swing low; BUY angle would be negative")
    return 180.0 * (math.sqrt(p) - math.sqrt(low))


def sell_angle(price, swing_high):
    """SELL movement from a confirmed swing high: theta = 180*(sqrt(H)-sqrt(P))."""
    p = _positive(price, "price")
    high = _positive(swing_high, "swing_high")
    if p > high:
        raise FormulaDirectionError("price is above the confirmed swing high; SELL angle would be negative")
    return 180.0 * (math.sqrt(high) - math.sqrt(p))


def projected_buy_level(swing_high, angle):
    """Owner-supplied BUY projection: (sqrt(H) - T/180)^2.

    Implemented exactly as supplied. The caller must validate that the result
    is on the BUY side; see `validate_projection_direction`.
    """
    high = _positive(swing_high, "swing_high")
    t = validate_angle(angle)
    root = math.sqrt(high) - t / 180.0
    if root <= 0:
        raise PriceDomainError("projection leaves the positive price domain")
    return root * root


def projected_sell_level(swing_low, angle):
    """Owner-supplied SELL projection: (sqrt(L) + T/180)^2.

    Implemented exactly as supplied. The caller must validate direction.
    """
    low = _positive(swing_low, "swing_low")
    t = validate_angle(angle)
    root = math.sqrt(low) + t / 180.0
    return root * root


def validate_projection_direction(side, anchor, level, current_price=None):
    """Check that a projected level is on the expected side of its anchor.

    BUY targets should sit above the anchor (and above current price when
    supplied). SELL targets should sit below the anchor.
    """
    side = str(side).upper()
    anchor = float(anchor)
    level = float(level)
    if not math.isfinite(level) or level <= 0:
        return False, "projected level is outside the positive price domain"
    if side == "BUY":
        if level <= anchor:
            return False, ("projected BUY level is at or below the supplied anchor "
                           "(direction mismatch between anchor and side)")
        if current_price is not None and level < float(current_price):
            return False, "projected BUY level is below current price"
        return True, ""
    if side == "SELL":
        if level >= anchor:
            return False, ("projected SELL level is at or above the supplied anchor "
                           "(direction mismatch between anchor and side)")
        if current_price is not None and level > float(current_price):
            return False, "projected SELL level is above current price"
        return True, ""
    raise FormulaError("side must be BUY or SELL")


def angle_equation_buy_target(swing_low, angle):
    """Reference target derived directly from the BUY angle equation.

    sqrt(P) = sqrt(L) + theta/180  ->  P = (sqrt(L) + theta/180)^2.
    Clearly labelled as a reference; it is not substituted for the owner
    formula.
    """
    low = _positive(swing_low, "swing_low")
    t = validate_angle(angle)
    return (math.sqrt(low) + t / 180.0) ** 2


def angle_equation_sell_target(swing_high, angle):
    """Reference target derived directly from the SELL angle equation:
    P = (sqrt(H) - theta/180)^2. Reference only."""
    high = _positive(swing_high, "swing_high")
    t = validate_angle(angle)
    root = math.sqrt(high) - t / 180.0
    if root <= 0:
        raise PriceDomainError("reference SELL target leaves the positive price domain")
    return root * root


# ---------------------------------------------------------------------------
# ATR and confirmed swings
# ---------------------------------------------------------------------------
def atr_series(candles, period=14):
    """Simple ATR series aligned to candle index; None until enough data."""
    out = [None] * len(candles)
    if not candles or period < 1:
        return out
    trs = []
    prev_close = None
    for i, bar in enumerate(candles):
        try:
            _, high, low, close = float(bar[0]), float(bar[2]), float(bar[3]), float(bar[4])
        except (TypeError, ValueError, IndexError):
            trs.append(None)
            continue
        if prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
        prev_close = close
        window = trs[max(0, i - period + 1):i + 1]
        if len(window) == period and all(v is not None and math.isfinite(v) for v in window):
            out[i] = sum(window) / period
    return out


def detect_swings(candles, *, left=2, right=2, atr_period=14,
                  min_prominence_atr=0.5, min_separation=3, timeframe="M15",
                  manual_pivots=None):
    """Detect confirmed pivot highs and lows without repainting.

    A pivot at index i is confirmed only when bar i+right is closed. The last
    `right` bars are never evaluated as pivots, so appending new candles cannot
    change a confirmed pivot. A candidate needs ATR prominence (distance from
    the opposite extreme in its window) and minimum bar separation from the
    previous confirmed pivot of the same kind.
    """
    timeframe = normalize_timeframe(timeframe)
    bars = [tuple(float(x) for x in bar[:5]) for bar in (candles or [])]
    n = len(bars)
    atr = atr_series(bars, atr_period)
    pivots = []
    last_by_kind = {"high": None, "low": None}
    left = max(1, int(left))
    right = max(1, int(right))
    min_separation = max(1, int(min_separation))
    min_prominence_atr = max(0.0, float(min_prominence_atr))

    if n >= left + right + 1:
        for i in range(left, n - right):
            bar = bars[i]
            window = bars[i - left:i + right + 1]
            a = atr[i]
            if a is None:
                continue
            high_i, low_i = bar[2], bar[3]
            others_high = [w[2] for j, w in enumerate(window, start=i - left) if j != i]
            others_low = [w[3] for j, w in enumerate(window, start=i - left) if j != i]
            if high_i > max(others_high):
                prominence = high_i - min(w[3] for w in window)
                if prominence >= a * min_prominence_atr:
                    prev = last_by_kind["high"]
                    if prev is None or i - prev.index >= min_separation:
                        pivots.append(_pivot("high", i, bars, right, manual=False))
                        last_by_kind["high"] = pivots[-1]
            if low_i < min(others_low):
                prominence = max(w[2] for w in window) - low_i
                if prominence >= a * min_prominence_atr:
                    prev = last_by_kind["low"]
                    if prev is None or i - prev.index >= min_separation:
                        pivots.append(_pivot("low", i, bars, right, manual=False))
                        last_by_kind["low"] = pivots[-1]

    if manual_pivots:
        manual_items = []
        for item in manual_pivots:
            kind = str(item.get("kind", "")).lower()
            if kind not in ("high", "low"):
                continue
            price = float(item["price"])
            index = item.get("index")
            ts = item.get("ts")
            if index is None and ts is not None:
                index = min(range(n), key=lambda k: abs(bars[k][0] - float(ts))) if n else None
            if index is None or not (0 <= int(index) < n):
                continue
            index = int(index)
            manual_items.append((kind, index, price))
        # Manual override replaces automatic pivots of the same kind from the
        # overridden bar onward; earlier confirmed history stays intact.
        for kind, index, price in manual_items:
            pivots = [p for p in pivots if not (p.kind == kind and p.index >= index)]
            pivots.append(dataclasses.replace(
                _pivot(kind, index, bars, 0, manual=True), price=price,
                confirmed_index=index, confirmed_ts=bars[index][0],
            ))
    pivots.sort(key=lambda p: (p.index, p.kind))
    return pivots


@dataclasses.dataclass(frozen=True)
class Pivot:
    kind: str
    index: int
    ts: float
    price: float
    confirmed_index: int
    confirmed_ts: float
    manual: bool = False

    def as_dict(self):
        return {
            "kind": self.kind,
            "index": self.index,
            "ts": self.ts,
            "time_utc": _iso(self.ts),
            "price": round(self.price, 6),
            "confirmed_index": self.confirmed_index,
            "confirmed_ts": self.confirmed_ts,
            "confirmed_time_utc": _iso(self.confirmed_ts),
            "confirmed": True,
            "source": "manual_override" if self.manual else "confirmed_pivot",
        }


def _pivot(kind, index, bars, right, manual):
    return Pivot(
        kind=kind,
        index=index,
        ts=bars[index][0],
        price=bars[index][2] if kind == "high" else bars[index][3],
        confirmed_index=min(len(bars) - 1, index + right),
        confirmed_ts=bars[min(len(bars) - 1, index + right)][0],
        manual=manual,
    )


def pivots_asof(candles, asof_index, **kwargs):
    """Detect swings using only candles up to asof_index (no lookahead)."""
    if asof_index < 0 or asof_index >= len(candles):
        raise IndexError("asof_index out of range")
    return detect_swings(candles[:asof_index + 1], **kwargs)


def latest_pivots(pivots):
    highs = [p for p in pivots if p.kind == "high"]
    lows = [p for p in pivots if p.kind == "low"]
    return (highs[-1] if highs else None, lows[-1] if lows else None)


def _iso(ts):
    if ts is None:
        return None
    try:
        return _dt.datetime.fromtimestamp(float(ts), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _nearest_angle(theta):
    if theta is None or not math.isfinite(theta) or theta < 0:
        return None
    best = min(ANGLES, key=lambda a: abs(a - theta))
    return {
        "angle": best,
        "distance_degrees": round(abs(best - theta), 4),
        "theta": round(theta, 4),
        "reached": theta >= best - 1e-9,
    }


def _next_angle(theta):
    for angle in ANGLES:
        if angle >= theta - 1e-9:
            return angle
    return ANGLES[-1]


def _projection_list(side, anchor, current_price):
    """Owner formula list + explicit direction validation for each angle."""
    out = []
    for angle in ANGLES:
        item = {"angle": angle, "price": None, "distance": None,
                "distance_pct": None, "valid": False, "reason": ""}
        try:
            if side == "BUY":
                price = projected_buy_level(anchor, angle)
            else:
                price = projected_sell_level(anchor, angle)
            ok, reason = validate_projection_direction(side, anchor, price, current_price)
            item["price"] = round(price, 6)
            item["distance"] = round(price - current_price, 6) if current_price is not None else None
            item["distance_pct"] = round((price - current_price) / current_price * 100.0, 4) if current_price else None
            item["valid"] = bool(ok)
            item["reason"] = reason
        except FormulaError as exc:
            item["reason"] = str(exc)
        out.append(item)
    return out


def _reference_list(side, anchor, current_price):
    """Targets derived directly from the owner's angle equation."""
    out = []
    for angle in ANGLES:
        item = {"angle": angle, "price": None, "distance": None,
                "distance_pct": None, "valid": False, "reason": ""}
        try:
            price = (angle_equation_buy_target(anchor, angle) if side == "BUY"
                     else angle_equation_sell_target(anchor, angle))
            ok, reason = validate_projection_direction(side, anchor, price, current_price)
            item["price"] = round(price, 6)
            item["distance"] = round(price - current_price, 6) if current_price is not None else None
            item["distance_pct"] = round((price - current_price) / current_price * 100.0, 4) if current_price else None
            item["valid"] = bool(ok)
            item["reason"] = reason
        except FormulaError as exc:
            item["reason"] = str(exc)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
def analyze(candles, *, symbol="XAUUSD", timeframe="M15", provider="unknown",
            data_state="MISSING", freshness_s=None, latest_candle_ts=None,
            left=2, right=2, atr_period=14, min_prominence_atr=0.5,
            min_separation=3, manual_pivots=None, now=None):
    """Build the read-only Gann analysis record used by the dashboard."""
    timeframe = normalize_timeframe(timeframe)
    bars = [tuple(float(x) for x in bar[:5]) for bar in (candles or [])]
    pivots = detect_swings(
        bars, left=left, right=right, atr_period=atr_period,
        min_prominence_atr=min_prominence_atr, min_separation=min_separation,
        timeframe=timeframe, manual_pivots=manual_pivots,
    )
    high, low = latest_pivots(pivots)
    confirmation_status = "unconfirmed"
    if high and low:
        confirmation_status = "manual_override" if (high.manual or low.manual) else "confirmed"
    elif high or low:
        confirmation_status = "partial"

    generated_at = int(now if now is not None else _dt.datetime.now(_dt.timezone.utc).timestamp())
    current_price = bars[-1][4] if bars else None
    angle_info = {}
    nearest = {}
    if current_price is not None:
        if low is not None:
            try:
                theta = buy_angle(current_price, low.price)
                angle_info["buy"] = {"value": round(theta, 6), "valid": True, "reason": "",
                                     "swing_low": round(low.price, 6)}
                nearest["buy"] = _nearest_angle(theta)
                nearest["buy"]["next_angle"] = _next_angle(theta)
            except FormulaError as exc:
                angle_info["buy"] = {"value": None, "valid": False, "reason": str(exc)}
        else:
            angle_info["buy"] = {"value": None, "valid": False, "reason": "no confirmed swing low"}
        if high is not None:
            try:
                theta = sell_angle(current_price, high.price)
                angle_info["sell"] = {"value": round(theta, 6), "valid": True, "reason": "",
                                      "swing_high": round(high.price, 6)}
                nearest["sell"] = _nearest_angle(theta)
                nearest["sell"]["next_angle"] = _next_angle(theta)
            except FormulaError as exc:
                angle_info["sell"] = {"value": None, "valid": False, "reason": str(exc)}
        else:
            angle_info["sell"] = {"value": None, "valid": False, "reason": "no confirmed swing high"}

    owner_levels = {"buy": [], "sell": []}
    reference_levels = {"buy": [], "sell": []}
    limitations = []
    if high is not None:
        owner_levels["buy"] = _projection_list("BUY", high.price, current_price)
        owner_levels["sell"] = _projection_list("SELL", low.price, current_price) if low else []
        # Owner formula uses H for BUY and L for SELL (supplied separately).
        reference_levels["buy"] = _reference_list("BUY", low.price, current_price) if low else []
        reference_levels["sell"] = _reference_list("SELL", high.price, current_price)
    elif low is not None:
        owner_levels["sell"] = _projection_list("SELL", low.price, current_price)

    # Explicitly report the direction observation for the supplied formulas.
    if current_price is not None and high is not None and low is not None:
        buy_sample = owner_levels["buy"][0] if owner_levels["buy"] else None
        sell_sample = owner_levels["sell"][0] if owner_levels["sell"] else None
        if buy_sample and not buy_sample["valid"] and "direction mismatch" in buy_sample["reason"]:
            limitations.append(
                "Supplied BUY projection (sqrt(H) - T/180)^2 lands below swing high H; "
                "direction validation flags it. No convention was substituted: the "
                "angle-equation reference targets are shown separately."
            )
        if sell_sample and not sell_sample["valid"] and "direction mismatch" in sell_sample["reason"]:
            limitations.append(
                "Supplied SELL projection (sqrt(L) + T/180)^2 lands above swing low L; "
                "direction validation flags it. No convention was substituted: the "
                "angle-equation reference targets are shown separately."
            )
    if confirmation_status != "confirmed":
        limitations.append("Swing confirmation is incomplete; Gann values are not actionable.")
    if data_state not in ("REALTIME", "DELAYED"):
        limitations.append(f"Provider data state is {data_state}; freshness must be checked before use.")

    checks = {
        "data_fresh_enough": data_state in ("REALTIME", "DELAYED"),
        "both_swings_confirmed": bool(high and low),
        "price_inside_swing_range": bool(
            current_price is not None and high and low and low.price <= current_price <= high.price
        ),
        "formula_direction_valid": bool(
            any(item["valid"] for item in owner_levels["buy"])
            or any(item["valid"] for item in owner_levels["sell"])
        ),
    }
    score = 0
    reasons = []
    if data_state == "REALTIME":
        score += 25; reasons.append("provider data is realtime")
    elif data_state == "DELAYED":
        score += 15; reasons.append("provider data is delayed")
    elif data_state == "HISTORICAL":
        score += 5; reasons.append("historical data only")
    else:
        reasons.append(f"data state {data_state} adds no confidence")
    if high and low:
        score += 25; reasons.append("both swing high and low are confirmed")
    elif high or low:
        score += 10; reasons.append("only one swing is confirmed")
    if len(bars) >= max(50, left + right + atr_period + 5):
        score += 15; reasons.append("enough candles for ATR and confirmation")
    if not any("direction validation flags it" in x for x in limitations):
        score += 15; reasons.append("projection direction validation passed")
    else:
        reasons.append("supplied projection direction mismatch is flagged")
    if checks["price_inside_swing_range"]:
        score += 10; reasons.append("price is inside the confirmed swing range")
    score = max(0, min(100, score))
    confidence = {
        "score": score,
        "label": "high" if score >= 75 else ("medium" if score >= 50 else "low"),
        "reasons": reasons,
    }

    direction_bias = None
    if high and low:
        direction_bias = "up" if low.index >= high.index else "down"

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "generated_at": generated_at,
        "mode": "research_shadow_paper",
        "execution_enabled": False,
        "current_price": current_price,
        "provider": provider,
        "data_state": data_state,
        "freshness_s": freshness_s,
        "latest_candle_ts": latest_candle_ts,
        "bars": len(bars),
        "confirmation_status": confirmation_status,
        "confirmation_delay_bars": right,
        "swings": {
            "high": high.as_dict() if high else None,
            "low": low.as_dict() if low else None,
            "detection_timeframe": timeframe,
            "left_bars": left, "right_bars": right,
            "atr_period": atr_period,
            "min_prominence_atr": min_prominence_atr,
            "min_separation_bars": min_separation,
        },
        "pivot_timestamps": {
            "high": {"ts": high.ts, "time_utc": _iso(high.ts)} if high else None,
            "low": {"ts": low.ts, "time_utc": _iso(low.ts)} if low else None,
        },
        "angle": angle_info,
        "nearest_angle": nearest,
        "projected_levels": {
            "owner_formula": {
                "buy": owner_levels["buy"],
                "sell": owner_levels["sell"],
                "formula": {"buy": "(sqrt(H) - T/180)^2", "sell": "(sqrt(L) + T/180)^2"},
            },
            "angle_equation_reference": {
                "buy": reference_levels["buy"],
                "sell": reference_levels["sell"],
                "formula": {"buy": "(sqrt(L) + T/180)^2", "sell": "(sqrt(H) - T/180)^2"},
                "note": "Reference derived directly from the supplied angle equations; shown separately, never substituted.",
            },
        },
        "direction_bias": direction_bias,
        "confidence": confidence,
        "checks": checks,
        "limitations": limitations,
        "separate_from_signals": True,
        "note": ("Gann analysis is a research calculation. It is not a trading signal "
                 "unless confirm_with_icc returns a shadow action."),
    }


def analyze_multi_timeframe(candles_by_timeframe, *, symbol="XAUUSD", **kwargs):
    """Run analysis independently for each timeframe; no cross-timeframe blending."""
    out = {}
    for timeframe, candles in (candles_by_timeframe or {}).items():
        out[normalize_timeframe(timeframe)] = analyze(candles, symbol=symbol, timeframe=timeframe, **kwargs)
    return out


def _check_flag(value):
    if isinstance(value, dict):
        return bool(value.get("agree")), str(value.get("detail", ""))
    return bool(value), ""


def confirm_with_icc(analysis, context, *, direction=None):
    """Independent confirmation from existing ICC logic.

    `context` must contain trend, volatility, momentum and support_resistance
    entries (bool or {"agree": bool, "detail": str}). All four must agree and
    must agree with the Gann swing bias before a shadow action is produced.
    The result always has execution_enabled=False.
    """
    context = context or {}
    required = ("trend", "volatility", "momentum", "support_resistance")
    checks = {}
    missing = []
    for key in required:
        if key not in context:
            missing.append(key)
            checks[key] = {"agree": False, "detail": "missing independent ICC confirmation"}
        else:
            agree, detail = _check_flag(context.get(key))
            checks[key] = {"agree": agree, "detail": detail}
    bias = analysis.get("direction_bias")
    action = "BUY" if bias == "up" else ("SELL" if bias == "down" else "NONE")
    if direction is not None and str(direction).upper() in ("BUY", "SELL"):
        requested = str(direction).upper()
        if requested != action:
            return {
                "action": "NONE", "mode": "shadow", "execution_enabled": False,
                "checks": checks, "missing": missing,
                "reason": f"requested {requested} conflicts with swing bias {bias}",
                "tradable": False,
            }
    confirmed = not missing and all(c["agree"] for c in checks.values()) and action != "NONE"
    if not confirmed:
        reasons = []
        if missing:
            reasons.append("missing: " + ", ".join(missing))
        failed = [k for k, v in checks.items() if not v["agree"]]
        if failed:
            reasons.append("disagree: " + ", ".join(failed))
        if action == "NONE":
            reasons.append("no confirmed swing bias")
        return {
            "action": "NONE", "mode": "shadow", "execution_enabled": False,
            "checks": checks, "missing": missing, "reason": "; ".join(reasons), "tradable": False,
        }
    return {
        "action": action, "mode": "shadow", "execution_enabled": False,
        "checks": checks, "missing": [], "tradable": False,
        "reason": "all four independent ICC checks agree; research/shadow record only, no order is placed",
    }
