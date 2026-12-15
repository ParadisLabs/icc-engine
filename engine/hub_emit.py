"""hub_emit — write trade and signal events into the engine outbox.

Used by engine.py (close_focus, record_signal). Nothing here raises into engine
logic: if the outbox write fails, the Telegram alert and the engine scan still
complete, and hub_sync retries the row on the next run.
"""

import json
import time


def focus_trade_id(f):
    return f"{f.get('symbol', '?')}|{f.get('direction', 0)}|{f.get('opened_ts', 0)}"


def signal_key(p):
    """Mirror engine.signal_id so the hub stores one row per setup.

    Kept as a local copy because engine.py imports this module lazily (a
    module-level import would be circular).
    """
    return (f"{p.get('symbol')}|{p.get('direction')}|{float(p.get('entry') or 0):.5f}"
            f"|{int(p.get('created_at') or 0)}")


def _write(con, event_id, ev_type, payload):
    try:
        con.execute(
            """CREATE TABLE IF NOT EXISTS outbox(
                event_id TEXT PRIMARY KEY, type TEXT, payload TEXT,
                created_at TEXT, sent INTEGER DEFAULT 0)"""
        )
        p = dict(payload)
        p["schema_version"] = 1
        p.setdefault("source", "engine")
        # The hub routes an event by its type, so the type has to be inside the
        # body — the outbox column never leaves this process. Without this the
        # hub answered 200 {"stored": false, "reason": "no event_id/type"} and
        # every event was silently discarded.
        p["type"] = ev_type
        p["event_id"] = event_id
        p.setdefault("occurred_at", int(time.time()))
        con.execute(
            "INSERT OR REPLACE INTO outbox(event_id,type,payload,created_at,sent) VALUES(?,?,?,?,0)",
            (event_id, ev_type, json.dumps(p),
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        )
        con.commit()
        return True
    except Exception as e:
        print(f"[hub] emit {ev_type} failed: {e}")
        return False


def _insert(con, ev_type, payload):
    p = dict(payload)
    p["source"] = "engine"
    if _write(con, f"eng-{p['trade_id']}-{ev_type}", ev_type, p):
        print(f"[hub] queued {ev_type} for {p['trade_id']}")


def emit_opened(con, f):
    p = {
        "trade_id": focus_trade_id(f),
        "symbol": f.get("symbol", "?"),
        "side": "BUY" if f.get("direction") == 1 else "SELL",
        "tier": str(f.get("tier", "TAKE")).lower(),
        "strategy": "core",
        "entry": f.get("entry"),
        "sl": f.get("sl"),
        "occurred_at": int(f.get("opened_ts") or time.time()),
    }
    _insert(con, "trade.opened", p)


def emit_signal(con, p, status, reason=""):
    """Queue the setup itself for the dashboard (Phase 6A).

    Telegram already carries the alert; this is the second delivery leg, so the
    same signal is visible and auditable in OpsHub. One row per setup+status, so
    a repeated scan cannot duplicate it, and a failed send is simply retried by
    hub_sync from the durable outbox.
    """
    if not p:
        return False
    try:
        risk = abs(float(p.get("entry") or 0) - float(p.get("sl") or 0))
        tp_r = p.get("tp")
        tp_r_value = float(tp_r) if tp_r is not None and risk > 0 and abs(float(tp_r)) < 50 else None
        direction = int(p.get("direction") or 0)
        tp_price = None
        if tp_r_value is not None and risk > 0:
            # Same arithmetic as tp_price_from(): entry + direction * risk * R.
            tp_price = float(p.get("entry") or 0) + (1 if direction == 1 else -1) * risk * tp_r_value
        payload = {
            "signal_id": signal_key(p),
            "symbol": str(p.get("symbol") or "").upper(),
            "direction": direction,
            "side": "BUY" if direction == 1 else "SELL",
            "tf": str(p.get("tf") or ""),
            "entry": float(p.get("entry") or 0),
            "sl": float(p.get("sl") or 0),
            # `tp` in engine state is a multiple of risk, not a price. The
            # multiple and the derived price are both sent so the hub never
            # rounds or guesses. `tp` holds the price.
            "tp": tp_price,
            "tp_price": tp_price,
            "tp_r": tp_r_value,
            "tier": str(p.get("tier") or ""),
            "quality": float(p.get("quality") or 0),
            "momentum": float(p.get("momentum") or 0),
            "session": str(p.get("session") or ""),
            "regime": int(p.get("regime") or 0),
            "status": str(status),
            "reason": str(reason or "")[:400],
            "created_at": int(p.get("created_at") or time.time()),
            "bar_ts": p.get("bar_ts"),
            "realized_r": float(p.get("realized_r")) if p.get("realized_r") is not None else None,
            "exit_price": float(p.get("exit_price")) if p.get("exit_price") is not None else None,
            "source": "icc-engine",
        }
        ev_type = "signal.emitted" if str(status) == "pending" else "signal.updated"
        ok = _write(con, f"sig-{payload['signal_id']}-{status}-{int(p.get('created_at') or 0)}", ev_type, payload)
        if ok:
            print(f"[hub] queued {ev_type} {payload['symbol']} {status}")
        return ok
    except Exception as e:
        print(f"[hub] signal emit failed: {e}")
        return False


def emit_closed(con, f, r, path=None):
    path = path or {}
    p = {
        "trade_id": focus_trade_id(f),
        "symbol": f.get("symbol", "?"),
        "side": "BUY" if f.get("direction") == 1 else "SELL",
        "tier": str(f.get("tier", "TAKE")).lower(),
        "strategy": "core",
        "entry": f.get("entry"),
        "realized_r": round(float(r), 3),
        "mfe_r": round(float(f.get("mfe", 0.0)), 3),
        "mae_r": round(float(f.get("mae", 0.0)), 3),
        "peak_r": round(float(path.get("peak_r") or f.get("peak_r", 0.0)), 3),
        "occurred_at": int(time.time()),
    }
    _insert(con, "trade.closed", p)
