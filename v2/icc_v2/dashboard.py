"""Read-only, JSON-safe workspace contract for OpsHub.

This module deliberately has no broker or network side effects. Callers pass
market data and research results already obtained by the engine; the returned
snapshot preserves provenance and makes unavailable values explicit.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from math import isfinite
from typing import Any, Iterable, Mapping


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value):
        return {key: _json_value(item) for key, item in asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, float) and not isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def build_workspace_snapshot(
    *,
    watchlist: Iterable[str] = (),
    quotes: Mapping[str, Mapping[str, Any]] | None = None,
    candles: Mapping[str, Iterable[Any]] | None = None,
    setups: Iterable[Any] = (),
    backtest: Mapping[str, Any] | None = None,
    paper_events: Iterable[Mapping[str, Any]] = (),
    generated_at: int | None = None,
) -> dict[str, Any]:
    """Build the read-only ICC workspace payload.

    Quote rows must identify their source and event/receive timestamps.
    Missing quote data is represented as unavailable, never as a zero price.
    """
    now = int(generated_at if generated_at is not None else datetime.now(timezone.utc).timestamp())
    quote_map = quotes or {}
    instruments = []
    for raw_symbol in watchlist:
        symbol = str(raw_symbol).strip().upper()
        if not symbol:
            continue
        quote = quote_map.get(symbol)
        if not isinstance(quote, Mapping):
            instruments.append({
                "symbol": symbol, "available": False, "status": "unavailable",
                "price": None, "source": None, "event_time_ms": None,
                "received_at_ms": None,
            })
            continue
        source = str(quote.get("source") or quote.get("venue") or "").strip() or None
        price = quote.get("price", quote.get("last"))
        instruments.append({
            "symbol": symbol,
            "available": price is not None and source is not None,
            "status": "live" if price is not None and source is not None else "incomplete",
            "price": _json_value(price),
            "change_pct": _json_value(quote.get("change_pct")),
            "source": source,
            "event_time_ms": quote.get("event_time_ms"),
            "received_at_ms": quote.get("received_at_ms"),
            "market_type": quote.get("market_type"),
        })

    chart_data = {}
    for symbol, rows in (candles or {}).items():
        chart_data[str(symbol).upper()] = [_json_value(row) for row in list(rows)[-500:]]

    setup_rows = [_json_value(row) for row in setups]
    event_rows = [_json_value(row) for row in paper_events]
    return {
        "schema_version": 1,
        "generated_at": now,
        "mode": "read_only_research_and_paper",
        "live_execution_enabled": False,
        "watchlist": instruments,
        "charts": chart_data,
        "setups": setup_rows,
        "backtest": _json_value(backtest) if backtest is not None else {
            "available": False, "reason": "No backtest result supplied"
        },
        "paper_trading": {
            "available": bool(event_rows),
            "events": event_rows[-200:],
            "event_count": len(event_rows),
        },
        "provenance": {
            "prices_require_source_and_timestamps": True,
            "missing_values_are_not_zero": True,
            "snapshot_only_data_is_not_streaming": True,
        },
    }
