import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from icc_v2.data.alpaca_paper import (
    PAPER_TRADING_URL,
    AlpacaPaper,
    AlpacaPaperAuthenticationError,
    AlpacaPaperError,
    AlpacaPaperExecutionDisabled,
)


class FakeResponse:
    def __init__(self, payload=None):
        self.payload = b"" if payload is None else json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


class AlpacaPaperTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.open_orders = []

        def opener(request, timeout):
            body = request.data.decode() if request.data else None
            self.calls.append({
                "url": request.full_url,
                "method": request.get_method(),
                "key_id": request.get_header("Apca-api-key-id"),
                "secret": request.get_header("Apca-api-secret-key"),
                "body": json.loads(body) if body else None,
            })
            path = request.full_url.removeprefix(PAPER_TRADING_URL)
            if path == "/v2/account":
                return FakeResponse({"status": "ACTIVE", "trading_blocked": False})
            if path == "/v2/assets/AAPL":
                return FakeResponse({"symbol": "AAPL", "class": "us_equity", "tradable": True})
            if path == "/v2/assets/BTC%2FUSD":
                return FakeResponse({"symbol": "BTC/USD", "class": "crypto", "tradable": True})
            if path == "/v2/positions":
                return FakeResponse([{"symbol": "AAPL", "qty": "5"}, {"symbol": "BTCUSD", "qty": "0.01"}])
            if path.startswith("/v2/orders?") and request.get_method() == "GET":
                return FakeResponse(self.open_orders)
            if path == "/v2/orders" and request.get_method() == "POST":
                return FakeResponse({"id": "paper-order-123", "status": "accepted"})
            return FakeResponse([])

        self.adapter = AlpacaPaper(
            "paper-key-id", "paper-secret", urlopen_fn=opener
        )
        self.opener = opener

    def test_adapter_is_hard_locked_to_paper_endpoint(self):
        self.assertEqual(self.adapter.base_url, PAPER_TRADING_URL)
        with self.assertRaises(ValueError):
            AlpacaPaper("key", "secret", base_url="https://api.alpaca.markets")
        with self.assertRaises(AttributeError):
            self.adapter.base_url = "https://api.alpaca.markets"

    def test_from_env_uses_only_separately_named_paper_credentials(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_API_KEY_ID": "paper-id",
            "ALPACA_PAPER_API_SECRET_KEY": "paper-secret",
            "APCA_API_KEY_ID": "live-id",
            "APCA_API_SECRET_KEY": "live-secret",
        }, clear=True):
            adapter = AlpacaPaper.from_env(urlopen_fn=self.opener)
        self.assertEqual(adapter.base_url, PAPER_TRADING_URL)
        self.assertEqual(adapter._api_key_id, "paper-id")
        self.assertEqual(adapter._api_secret_key, "paper-secret")

    def test_order_requires_both_explicit_human_approval_and_runtime_gate(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AlpacaPaperExecutionDisabled):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty=1, side="buy", limit_price=100,
                    asset_type="equity", max_notional_usd=100,
                    client_order_id="icc-test-1", human_approved=True,
                )
            with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
                with self.assertRaises(AlpacaPaperExecutionDisabled):
                    self.adapter.submit_limit_order(
                        symbol="AAPL", qty=1, side="buy", limit_price=100,
                        asset_type="equity", max_notional_usd=100,
                        client_order_id="icc-test-2", human_approved=False,
                    )

    def test_human_approved_capped_order_uses_paper_host_and_limit_only(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            result = self.adapter.submit_limit_order(
                symbol="AAPL", qty="2", side="buy", limit_price="100.00",
                asset_type="equity", max_notional_usd="200",
                client_order_id="icc-paper-aapl-001", human_approved=True,
            )
        self.assertEqual(result["id"], "paper-order-123")
        order = self.calls[-1]
        self.assertEqual(order["url"], PAPER_TRADING_URL + "/v2/orders")
        self.assertEqual(order["method"], "POST")
        self.assertEqual(order["key_id"], "paper-key-id")
        self.assertEqual(order["secret"], "paper-secret")
        self.assertEqual(order["body"]["type"], "limit")
        self.assertEqual(order["body"]["qty"], "2")
        self.assertEqual(order["body"]["limit_price"], "100.00")
        self.assertEqual(order["body"]["time_in_force"], "day")
        self.assertEqual(order["body"]["client_order_id"], "icc-paper-aapl-001")

    def test_notional_cap_and_short_selling_are_rejected(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            with self.assertRaisesRegex(ValueError, "exceeds max_notional_usd"):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty=3, side="buy", limit_price=100,
                    asset_type="equity", max_notional_usd=200,
                    client_order_id="icc-paper-cap", human_approved=True,
                )
            with self.assertRaisesRegex(AlpacaPaperError, "exceeds the existing long"):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty=6, side="sell", limit_price=100,
                    asset_type="equity", max_notional_usd=600,
                    client_order_id="icc-paper-short", human_approved=True,
                )

    def test_open_sell_orders_reserve_existing_long_quantity(self):
        self.open_orders = [{
            "symbol": "AAPL", "side": "sell", "qty": "4", "filled_qty": "1",
        }]
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            with self.assertRaisesRegex(AlpacaPaperError, "unreserved existing long"):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty="2.01", side="sell", limit_price="100",
                    asset_type="equity", max_notional_usd="201",
                    client_order_id="icc-paper-aapl-reserved-too-large",
                    human_approved=True,
                )
            self.assertFalse(any(c["method"] == "POST" for c in self.calls))
            result = self.adapter.submit_limit_order(
                symbol="AAPL", qty="2", side="sell", limit_price="100",
                asset_type="equity", max_notional_usd="200",
                client_order_id="icc-paper-aapl-reserved-safe",
                human_approved=True,
            )
        self.assertEqual(result["id"], "paper-order-123")
        self.assertTrue(any(c["url"].endswith("/v2/orders?status=open&limit=500") for c in self.calls))

    def test_sell_fails_closed_when_open_order_result_is_truncated(self):
        self.open_orders = [
            {"symbol": "AAPL", "side": "buy", "qty": "1", "filled_qty": "0"}
            for _ in range(500)
        ]
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            with self.assertRaisesRegex(AlpacaPaperError, "500-order limit"):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty="1", side="sell", limit_price="100",
                    asset_type="equity", max_notional_usd="100",
                    client_order_id="icc-paper-aapl-truncated-open-orders",
                    human_approved=True,
                )
        self.assertFalse(any(c["method"] == "POST" for c in self.calls))

    def test_crypto_uses_crypto_time_in_force_and_encoded_symbol(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            result = self.adapter.submit_limit_order(
                symbol="BTC/USD", qty="0.001", side="buy", limit_price="50000",
                asset_type="crypto", max_notional_usd="50",
                client_order_id="icc-paper-btc-001", human_approved=True,
                time_in_force="gtc",
            )
        self.assertEqual(result["id"], "paper-order-123")
        asset_call = next(c for c in self.calls if "/v2/assets/" in c["url"])
        self.assertIn("BTC%2FUSD", asset_call["url"])
        self.assertEqual(self.calls[-1]["body"]["time_in_force"], "gtc")

    def test_crypto_sell_matches_broker_position_symbol_without_slash(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            result = self.adapter.submit_limit_order(
                symbol="BTC/USD", qty="0.005", side="sell", limit_price="50000",
                asset_type="crypto", max_notional_usd="250",
                client_order_id="icc-paper-btc-sell-001", human_approved=True,
                time_in_force="gtc",
            )
        self.assertEqual(result["id"], "paper-order-123")

    def test_invalid_order_inputs_are_rejected_before_submission(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            with self.assertRaises(ValueError):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty=1, side="buy", limit_price=100,
                    asset_type="equity", max_notional_usd=100,
                    client_order_id="icc-test", human_approved=True,
                    time_in_force="ioc",
                )
            with self.assertRaises(ValueError):
                self.adapter.submit_limit_order(
                    symbol="AAPL", qty=0, side="buy", limit_price=100,
                    asset_type="equity", max_notional_usd=100,
                    client_order_id="icc-test", human_approved=True,
                )

    def test_account_positions_and_orders_are_readable_without_execution_gate(self):
        self.assertEqual(self.adapter.account()["status"], "ACTIVE")
        self.assertEqual(self.adapter.positions()[0]["symbol"], "AAPL")
        self.assertEqual(self.adapter.orders(), [])

    def test_cancel_requires_explicit_approval_and_uses_paper_host(self):
        with patch.dict(os.environ, {"ICC_ALPACA_PAPER_EXECUTION_ENABLED": "true"}):
            with self.assertRaises(AlpacaPaperExecutionDisabled):
                self.adapter.cancel_order("paper-order-123", human_approved=False)
            self.assertTrue(self.adapter.cancel_order("paper-order-123", human_approved=True))
        call = self.calls[-1]
        self.assertEqual(call["method"], "DELETE")
        self.assertEqual(call["url"], PAPER_TRADING_URL + "/v2/orders/paper-order-123")

    def test_authentication_errors_do_not_expose_paper_secret(self):
        def unauthorized(*_args, **_kwargs):
            raise HTTPError(PAPER_TRADING_URL, 401, "unauthorized", {}, None)
        adapter = AlpacaPaper("paper-id", "never-print-this-secret", urlopen_fn=unauthorized)
        with self.assertRaises(AlpacaPaperAuthenticationError) as ctx:
            adapter.account()
        self.assertNotIn("never-print-this-secret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
