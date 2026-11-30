"""Read-only preflight for the isolated Alpaca paper account.

Run with ALPACA_PAPER_API_KEY_ID and ALPACA_PAPER_API_SECRET_KEY set.
This script never submits, cancels or modifies an order.
"""
from __future__ import annotations

import json

from icc_v2.data.alpaca_paper import AlpacaPaper, PAPER_TRADING_URL


def main() -> int:
    client = AlpacaPaper.from_env()
    account = client.account()
    result = {
        "paper_only": client.paper_only,
        "endpoint": PAPER_TRADING_URL,
        "account_status": account.get("status"),
        "trading_blocked": account.get("trading_blocked"),
        "currency": account.get("currency"),
        "order_submission_performed": False,
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    if account.get("status") != "ACTIVE" or account.get("trading_blocked") is True:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
