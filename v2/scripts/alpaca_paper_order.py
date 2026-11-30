"""Submit one explicitly approved Alpaca paper limit order from a manual workflow run."""
from __future__ import annotations

import json
import os

from icc_v2.data.alpaca_paper import AlpacaPaper


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required workflow input: {name}")
    return value


def main() -> int:
    client = AlpacaPaper.from_env()
    result = client.submit_limit_order(
        symbol=required("ORDER_SYMBOL"),
        qty=required("ORDER_QTY"),
        side=required("ORDER_SIDE"),
        limit_price=required("ORDER_LIMIT_PRICE"),
        asset_type=required("ORDER_ASSET_TYPE"),
        max_notional_usd=required("ORDER_MAX_NOTIONAL_USD"),
        client_order_id=required("ORDER_CLIENT_ID"),
        time_in_force=os.environ.get("ORDER_TIME_IN_FORCE") or None,
        human_approved=os.environ.get("HUMAN_APPROVED", "").lower() == "true",
    )
    safe_result = {
        "paper_only": True,
        "order_id": result.get("id"),
        "status": result.get("status"),
        "symbol": result.get("symbol"),
        "qty": result.get("qty"),
        "side": result.get("side"),
        "type": result.get("type"),
        "limit_price": result.get("limit_price"),
        "time_in_force": result.get("time_in_force"),
    }
    print(json.dumps(safe_result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
