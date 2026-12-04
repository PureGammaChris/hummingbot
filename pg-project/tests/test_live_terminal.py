import unittest
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pgmm.live_journal import LiveOrder
from pgmm.live_terminal import confirmed_cancel_quantity, confirm_clear_open_orders


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    def order(self, venue):
        return LiveOrder("cl", venue, "ETH-USDT", "maker", "buy", D("3"), D("2000"), 1,
                         D("1.2"), "open", "42")

    def venue(self, name, wire_symbol, response):
        return SimpleNamespace(name=name, domain="main", exchange_symbol_associated_to_pair=AsyncMock(return_value=wire_symbol),
                               _api_get=AsyncMock(return_value=response))

    async def test_binance_auth_and_identity(self):
        data = dict(clientOrderId="cl", orderId=42, symbol="ETHUSDT", side="BUY",
                    origQty="3", status="CANCELED", executedQty="1.2")
        venue = self.venue("binance", "ETHUSDT", data)
        self.assertEqual(await confirmed_cancel_quantity(venue, self.order("binance")), D("1.2"))
        venue._api_get.assert_awaited_once_with(path_url="/order", is_auth_required=True,
                                                params={"symbol": "ETHUSDT", "origClientOrderId": "cl"})
        for key, bad in (("status", "PARTIALLY_FILLED"), ("side", "SELL"), ("orderId", 14), ("symbol", "ETHBTC"),
                         ("clientOrderId", "other"), ("origQty", "4"), ("executedQty", "3.01")):
            venue._api_get.return_value = {**data, key: bad}
            with self.assertRaises(ValueError):
                await confirmed_cancel_quantity(venue, self.order("binance"))

    async def test_kucoin_closed_partial_and_missing_receipt(self):
        data = dict(clientOid="cl", id="42", symbol="ETH-USDT", side="buy", size="3",
                    isActive=False, cancelExist=True, dealSize="1.2")
        venue = self.venue("kucoin", "ETH-USDT", {"code": "200000", "data": data})
        order = self.order("kucoin")
        self.assertEqual(await confirmed_cancel_quantity(venue, order), D("1.2"))
        venue._api_get.assert_awaited_once_with(path_url="/api/v1/orders/42", limit_id="GetOrders", is_auth_required=True)
        with self.assertRaises(ValueError):
            await confirmed_cancel_quantity(venue, replace(order, exchange_id=None))
        for key, bad in (("isActive", True), ("cancelExist", False), ("id", "24"), ("dealSize", "NaN")):
            venue._api_get.return_value = {"code": "200000", "data": {**data, key: bad}}
            with self.assertRaises(ValueError):
                await confirmed_cancel_quantity(venue, order)

    async def test_native_startup_checks_reject_unmanaged_and_ambiguous(self):
        venue = self.venue("binance", "ETHUSDT", [])
        await confirm_clear_open_orders(venue, "ETH-USDT")
        venue._api_get.assert_awaited_once_with(path_url="/openOrders", params={"symbol": "ETHUSDT"},
                                                limit_id="/account", is_auth_required=True)
        for response in ([{"id": 77}], {}, None):
            venue._api_get.return_value = response
            with self.assertRaises(ValueError):
                await confirm_clear_open_orders(venue, "ETH-USDT")
        empty = dict(currentPage=1, pageSize=50, totalPage=0, totalNum=0, items=[])
        venue = self.venue("kucoin", "ETH-USDT", {"code": "200000", "data": empty})
        await confirm_clear_open_orders(venue, "ETH-USDT")
        self.assertEqual(venue._api_get.await_args.kwargs["params"]["status"], "active")
        for unexpected in ({"items": [{"id": "9"}]}, {"totalNum": 1}, {"totalPage": 2},
                           {"currentPage": 2}, {"totalPage": False}, {"pageSize": None}):
            venue._api_get.return_value = {"code": "200000", "data": {**empty, **unexpected}}
            with self.assertRaises(ValueError):
                await confirm_clear_open_orders(venue, "ETH-USDT")

    async def test_private_contract(self):
        order = self.order("internal")
        venue = SimpleNamespace(name="internal", pg_confirm_no_open_orders=AsyncMock(return_value=True),
                                pg_confirm_cancel_quantity=AsyncMock(return_value=D("1.2")))
        await confirm_clear_open_orders(venue, "ETH-USDT")
        self.assertEqual(await confirmed_cancel_quantity(venue, order), D("1.2"))
        venue.pg_confirm_cancel_quantity.return_value = 1.2
        with self.assertRaises(ValueError):
            await confirmed_cancel_quantity(venue, order)
        venue.pg_confirm_no_open_orders.return_value = []
        with self.assertRaises(ValueError):
            await confirm_clear_open_orders(venue, "ETH-USDT")
