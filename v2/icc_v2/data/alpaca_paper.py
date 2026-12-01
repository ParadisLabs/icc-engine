"""Paper-only Alpaca Trading API adapter.

This adapter is intentionally isolated from live trading:
- the API host is hard-coded to Alpaca's paper Trading API;
- credentials must be separately named paper credentials;
- order submission requires both a runtime feature flag and explicit human approval;
- only limit orders are supported, with a caller-supplied notional ceiling;
- sell orders may only reduce an existing long position (no short selling).

It is for ICC V2 paper execution tests, not a live risk engine.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import os
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


PAPER_TRADING_URL = "https://paper-api.alpaca.markets"


class AlpacaPaperError(RuntimeError):
    """Base error for paper API failures."""


class AlpacaPaperAuthenticationError(AlpacaPaperError):
    """Paper credentials were rejected."""


class AlpacaPaperExecutionDisabled(AlpacaPaperError):
    """Paper order execution is not explicitly enabled."""


def _positive_decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive decimal") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} must be a positive decimal")
    return number


class AlpacaPaper:
    """Read account state and place explicitly approved, capped paper limit orders."""

    venue = "alpaca"
    market_type = "paper"
    paper_only = True

    def __init__(
        self,
        api_key_id: str,
        api_secret_key: str,
        *,
        base_url: str = PAPER_TRADING_URL,
        timeout: float = 10.0,
        urlopen_fn: Callable[..., Any] = urlopen,
    ) -> None:
        if not api_key_id or not api_key_id.strip():
            raise ValueError("Alpaca paper API key ID is required")
        if not api_secret_key or not api_secret_key.strip():
            raise ValueError("Alpaca paper API secret key is required")
        if base_url.rstrip("/") != PAPER_TRADING_URL:
            raise ValueError("Only the Alpaca paper Trading API endpoint is allowed")
        self._api_key_id = api_key_id.strip()
        self._api_secret_key = api_secret_key.strip()
        self.timeout = timeout
        self.urlopen_fn = urlopen_fn

    @property
    def base_url(self) -> str:
        """Read-only paper endpoint; requests never consult a mutable URL setting."""
        return PAPER_TRADING_URL

    @classmethod
    def from_env(cls, **kwargs: Any) -> "AlpacaPaper":
        """Load separately named paper credentials; never fall back to live keys."""
        return cls(
            os.environ.get("ALPACA_PAPER_API_KEY_ID", ""),
            os.environ.get("ALPACA_PAPER_API_SECRET_KEY", ""),
            **kwargs,
        )

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers = {
            "APCA-API-KEY-ID": self._api_key_id,
            "APCA-API-SECRET-KEY": self._api_secret_key,
            "Accept": "application/json",
            "User-Agent": "ICC-V2-Alpaca-Paper/0.1",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            PAPER_TRADING_URL + path,
            data=data,
            headers=headers,
            method=method.upper(),
        )
        try:
            with self.urlopen_fn(request, timeout=self.timeout) as response:
                raw = response.read()
            if not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AlpacaPaperError("Alpaca paper API returned invalid JSON") from exc
        except HTTPError as exc:
            if exc.code == 401:
                raise AlpacaPaperAuthenticationError(
                    "Alpaca paper credentials were rejected"
                ) from exc
            raise AlpacaPaperError(
                f"Alpaca paper API request failed with HTTP {exc.code}"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise AlpacaPaperError("Alpaca paper API request failed") from exc

    def account(self) -> dict[str, Any]:
        result = self._request("GET", "/v2/account")
        if not isinstance(result, dict):
            raise AlpacaPaperError("Unexpected Alpaca account response")
        return result

    def positions(self) -> list[dict[str, Any]]:
        result = self._request("GET", "/v2/positions")
        if not isinstance(result, list):
            raise AlpacaPaperError("Unexpected Alpaca positions response")
        return result

    def orders(self, *, status: str = "open", limit: int = 100) -> list[dict[str, Any]]:
        if status not in {"open", "closed", "all"}:
            raise ValueError("status must be open, closed or all")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        result = self._request("GET", f"/v2/orders?status={status}&limit={limit}")
        if not isinstance(result, list):
            raise AlpacaPaperError("Unexpected Alpaca orders response")
        return result

    def asset(self, symbol: str) -> dict[str, Any]:
        normalized = self._symbol(symbol)
        result = self._request("GET", f"/v2/assets/{quote(normalized, safe='')}")
        if not isinstance(result, dict):
            raise AlpacaPaperError("Unexpected Alpaca asset response")
        return result

    @staticmethod
    def _symbol(symbol: str) -> str:
        value = str(symbol or "").strip().upper()
        if not value or len(value) > 24 or not re.fullmatch(r"[A-Z0-9./-]+", value):
            raise ValueError("Invalid Alpaca symbol")
        return value

    @staticmethod
    def _execution_authorized(human_approved: bool) -> None:
        if not human_approved:
            raise AlpacaPaperExecutionDisabled(
                "A human must explicitly approve this paper order"
            )
        if os.environ.get("ICC_ALPACA_PAPER_EXECUTION_ENABLED", "").lower() != "true":
            raise AlpacaPaperExecutionDisabled(
                "ICC_ALPACA_PAPER_EXECUTION_ENABLED is not true"
            )

    def submit_limit_order(
        self,
        *,
        symbol: str,
        qty: Any,
        side: str,
        limit_price: Any,
        asset_type: str,
        max_notional_usd: Any,
        client_order_id: str,
        human_approved: bool = False,
        time_in_force: str | None = None,
    ) -> dict[str, Any]:
        """Submit one human-approved, capped paper limit order.

        Asset type must be explicitly classified as 'equity' or 'crypto'.
        The cap is qty × limit_price. Short selling, market orders, options,
        bracket orders and live endpoints are intentionally unsupported.
        """
        self._execution_authorized(human_approved)
        normalized = self._symbol(symbol)
        quantity = _positive_decimal(qty, "qty")
        price = _positive_decimal(limit_price, "limit_price")
        cap = _positive_decimal(max_notional_usd, "max_notional_usd")
        if quantity * price > cap:
            raise ValueError("Order notional exceeds max_notional_usd")
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if asset_type not in {"equity", "crypto"}:
            raise ValueError("asset_type must be equity or crypto")
        if not client_order_id or len(client_order_id) > 128:
            raise ValueError("client_order_id is required and must be at most 128 characters")

        tif = time_in_force or ("day" if asset_type == "equity" else "gtc")
        allowed_tif = {"day", "gtc"} if asset_type == "equity" else {"gtc", "ioc"}
        if tif not in allowed_tif:
            raise ValueError(f"Unsupported time_in_force for {asset_type}")

        account = self.account()
        if account.get("status") != "ACTIVE" or account.get("trading_blocked") is True:
            raise AlpacaPaperError("Alpaca paper account is not authorized for trading")

        asset = self.asset(normalized)
        expected_class = "us_equity" if asset_type == "equity" else "crypto"
        if asset.get("class") != expected_class or asset.get("tradable") is not True:
            raise AlpacaPaperError("Asset is not tradable in the requested paper asset class")

        if side == "sell":
            normalized_position_symbol = normalized.replace("/", "")
            position = next(
                (p for p in self.positions()
                 if str(p.get("symbol", "")).upper().replace("/", "") == normalized_position_symbol),
                None,
            )
            held = _positive_decimal(position.get("qty"), "position qty") if position else Decimal("0")

            # Reserve shares/units already committed to open sell orders. Without
            # this check, two individually valid sells could fill and create a short.
            open_orders = self.orders(status="open", limit=500)
            if len(open_orders) >= 500:
                raise AlpacaPaperError(
                    "Cannot verify sell capacity because the open-order result reached its 500-order limit"
                )
            reserved = Decimal("0")
            for order in open_orders:
                order_symbol = str(order.get("symbol", "")).upper().replace("/", "")
                if order_symbol != normalized_position_symbol or str(order.get("side", "")).lower() != "sell":
                    continue
                try:
                    order_qty = _positive_decimal(order.get("qty"), "open sell order qty")
                    filled_qty = Decimal(str(order.get("filled_qty", "0")))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise AlpacaPaperError("Alpaca returned invalid open sell order quantities") from exc
                if not filled_qty.is_finite() or filled_qty < 0 or filled_qty > order_qty:
                    raise AlpacaPaperError("Alpaca returned invalid open sell order quantities")
                reserved += order_qty - filled_qty

            available = max(Decimal("0"), held - reserved)
            if quantity > available:
                raise AlpacaPaperError(
                    "Paper sell quantity exceeds the existing long position; unreserved existing long quantity is insufficient"
                )

        payload = {
            "symbol": normalized,
            "qty": format(quantity, "f"),
            "side": side,
            "type": "limit",
            "time_in_force": tif,
            "limit_price": format(price, "f"),
            "client_order_id": client_order_id,
        }
        result = self._request("POST", "/v2/orders", payload)
        if not isinstance(result, dict) or not result.get("id"):
            raise AlpacaPaperError("Alpaca paper API returned an unexpected order response")
        return result

    def cancel_order(
        self,
        order_id: str,
        *,
        human_approved: bool = False,
    ) -> bool:
        """Cancel one paper order only after explicit human approval."""
        self._execution_authorized(human_approved)
        if not order_id or len(order_id) > 128 or not re.fullmatch(r"[A-Za-z0-9-]+", order_id):
            raise ValueError("Invalid Alpaca order ID")
        self._request("DELETE", f"/v2/orders/{quote(order_id, safe='')}")
        return True
