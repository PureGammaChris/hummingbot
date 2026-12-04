"""Offline Hummingbot live adapter acceptance test. Use the pinned image with --network none."""

import asyncio
import json
from contextlib import ExitStack
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch
from urllib.parse import urlsplit

import yaml
from bidict import bidict
from hummingbot.connector.exchange.binance.binance_exchange import BinanceExchange
from hummingbot.connector.exchange.kucoin.kucoin_exchange import KucoinExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.logger.logger import HummingbotLogger

D = Decimal
PAIR = "ETH-USDT"


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status = status

    async def json(self):
        return self.data

    async def text(self):
        return json.dumps(self.data)


class OfflineTransport:
    """Return exchange-shaped responses after the real connector signs its request."""

    def __init__(self):
        self.maker = []
        self.hedge = []
        self.cancels = []
        self.startup_queries = []
        self.unmanaged_venue = None
        self.reject_hedges = False
        self.unexpected = []

    async def call(self, request):
        url = urlsplit(request.url)
        method = request.method.name
        if method == "GET" and url.hostname == "api.binance.com" and url.path.endswith("/openOrders"):
            assert request.params["symbol"] == "ETHUSDT" and request.params["signature"]
            self.startup_queries.append("binance")
            return Response([{"orderId": 901}] if self.unmanaged_venue == "binance" else [])
        if method == "GET" and url.hostname == "api.kucoin.com" and url.path == "/api/v1/orders":
            assert request.headers["KC-API-SIGN"] and request.params["symbol"] == PAIR
            assert request.params["status"] == "active"
            self.startup_queries.append("kucoin")
            items = [{"id": "902"}] if self.unmanaged_venue == "kucoin" else []
            return Response({"code": "200000", "data": {"currentPage": 1, "pageSize": 50,
                            "totalNum": len(items), "totalPage": len(items), "items": items}})
        if url.hostname == "api.binance.com" and url.path.endswith("/order"):
            if method == "POST":
                payload = dict(request.data)
                assert request.headers["X-MBX-APIKEY"] == "fixture"
                assert payload["signature"] and payload["timestamp"]
                self.maker.append(payload)
                return Response({"orderId": 1000 + len(self.maker), "transactTime": 101000})
            if method == "GET":
                cid = request.params["origClientOrderId"]
                index = next(i for i, order in enumerate(self.maker) if order["newClientOrderId"] == cid)
                order = self.maker[index]
                return Response({"clientOrderId": cid, "symbol": order["symbol"], "side": order["side"],
                                 "status": "CANCELED", "orderId": 1001 + index, "origQty": order["quantity"],
                                 "executedQty": "0"})
            if method == "DELETE":
                self.cancels.append(request.params["origClientOrderId"])
                return Response({"status": "CANCELED"})
        if url.hostname == "api.kucoin.com" and "/orders" in url.path:
            assert request.headers["KC-API-KEY"] == "fixture" and request.headers["KC-API-SIGN"]
            if method == "POST":
                self.hedge.append(json.loads(request.data))
                if self.reject_hedges:
                    return Response({"code": "fixture-rejection", "msg": "order rejected"}, 400)
                return Response({"code": "200000", "data": {"orderId": str(2000 + len(self.hedge))}})
            if method == "DELETE":
                order_id = url.path.rsplit("/", 1)[-1]
                self.cancels.append(order_id)
                return Response({"data": {"cancelledOrderIds": [order_id], "orderId": order_id}})
        self.unexpected.append((method, url.path))
        raise AssertionError(f"unexpected fixture route {method} {url.path}")


def provision(connector, symbol, bid="1999.90", ask="2000.10"):
    connector._set_trading_pair_symbol_map(bidict({symbol: PAIR}))
    connector._time_synchronizer.add_time_offset_ms_sample(0)
    connector._trading_rules[PAIR] = TradingRule(
        trading_pair=PAIR, min_order_size=D(".001"), min_price_increment=D(".01"),
        min_base_amount_increment=D(".001"), min_notional_size=D("1"),
    )
    connector._account_balances.update(ETH=D("1"), USDT=D("10000"))
    connector._account_available_balances.update(connector._account_balances)
    book = OrderBook()
    book.apply_snapshot([OrderBookRow(float(bid), 4, 1)], [OrderBookRow(float(ask), 4, 1)], 1)
    connector.order_books[PAIR] = book
    connector._set_current_timestamp(100)
    return book


def exchanges():
    maker = BinanceExchange("fixture", "fixture", trading_pairs=[PAIR])
    hedge = KucoinExchange("fixture", "fixture", "fixture", trading_pairs=[PAIR])
    provision(maker, "ETHUSDT")
    provision(hedge, "ETH-USDT")
    return maker, hedge


async def settle():
    """Drain connector REST calls and asynchronous tracker state notifications."""
    for _ in range(32):
        await asyncio.sleep(0)


def tick(strategy, timestamp, *, update_books=False):
    strategy._set_current_timestamp(timestamp)
    strategy.order_tracker._set_current_timestamp(timestamp)
    for venue in strategy.connectors.values():
        venue._set_current_timestamp(timestamp)
        if update_books:
            book = venue.get_order_book(PAIR)
            sequence = max(book.last_diff_uid, book.snapshot_uid) + 1
            book.apply_diffs([OrderBookRow(1999.90, 4, sequence)], [], sequence)
    strategy.on_tick()


async def complete(venue, client_id, timestamp, trade_id="execution-1"):
    """Deliver a full execution through Hummingbot's order tracker, including a repeat."""
    order = venue.in_flight_orders[client_id]
    update = TradeUpdate(
        trade_id=trade_id, client_order_id=client_id, exchange_order_id=order.exchange_order_id,
        trading_pair=PAIR, fill_timestamp=timestamp, fill_price=order.price, fill_base_amount=order.amount,
        fill_quote_amount=order.price * order.amount, fee=AddedToCostTradeFee(),
    )
    venue._order_tracker.process_trade_update(update)
    venue._order_tracker.process_trade_update(update)
    await venue._order_tracker.process_order_update(
        OrderUpdate(PAIR, timestamp, OrderState.FILLED, client_id, order.exchange_order_id)
    )


async def scenario(adapter, settings, side, *, reject=False, unmanaged_venue=None):
    maker, hedge = exchanges()
    wire = OfflineTransport()
    wire.reject_hedges = reject
    wire.unmanaged_venue = unmanaged_venue
    log = EventLogger()
    maker.add_listener(MarketEvent.OrderFilled, log)

    with TemporaryDirectory() as tmp, ExitStack() as stack:
        stack.enter_context(patch.object(adapter, "data_path", return_value=tmp))
        # Use the real tracker, budget checker, symbol map and REST authentication.
        # The fixture supplies initial balances and market data in lieu of subscriptions.
        for venue in (maker, hedge):
            stack.enter_context(patch.object(type(venue), "ready", new_callable=PropertyMock, return_value=True))
        stack.enter_context(patch.object(MarketsRecorder, "get_instance"))
        stack.enter_context(patch.object(HummingbotLogger, "is_testing_mode", return_value=True))
        stack.enter_context(patch.object(RESTConnection, "call", new=wire.call))
        config = adapter.PGLiveConfig(**settings)
        assert config.enabled is False
        strategy = adapter.PGLiveMM({"binance": maker, "kucoin": hedge}, config)
        stack.callback(strategy._journal.close)
        stack.callback(strategy.listen_to_executor_actions_task.cancel)

        tick(strategy, 100)
        await settle()
        assert not wire.maker and not wire.hedge
        config.enabled = True
        tick(strategy, 101)
        await settle()  # Allow startup authenticated account queries to complete.
        tick(strategy, 101)
        tick(strategy, 102, update_books=True)
        tick(strategy, 102)  # Retry before the venue ACK arrives.
        await settle()

        if unmanaged_venue:
            assert unmanaged_venue in wire.startup_queries
            assert strategy._journal.halt_reason(), "startup orders must block strategy submission"
            assert not wire.maker and not wire.hedge and not wire.cancels and not wire.unexpected
            return
        assert sorted(wire.startup_queries) == ["binance", "kucoin"]
        assert not strategy._fault, strategy._fault
        assert len(wire.maker) == 2 and not wire.hedge, (len(wire.maker), wire.unexpected)
        assert {p["side"] for p in wire.maker} == {"BUY", "SELL"}
        for order in wire.maker:
            assert order["type"] == "LIMIT_MAKER" and order["symbol"] == "ETHUSDT"
            assert D(order["quantity"]) == config.quote_amount
            assert D(order["price"]) * config.quote_amount <= config.max_order_notional
            native = maker.in_flight_orders[order["newClientOrderId"]]
            assert native.exchange_order_id == strategy._journal.get_order(native.client_order_id).exchange_id
        primary, = [p for p in wire.maker if p["side"] == side]
        maker_id = primary["newClientOrderId"]
        await complete(maker, maker_id, 102)
        assert len(log.event_log) == 1
        strategy.did_fill_order(log.event_log[0])  # Simulate redelivery by a second source.
        signed = config.quote_amount if side == "BUY" else -config.quote_amount
        assert strategy._journal.snapshot(PAIR, D(2000)).maker_position == signed
        tick(strategy, 103)
        tick(strategy, 103)
        await settle()
        tick(strategy, 103)  # Re-evaluate after the opposite maker's cancellation is verified.
        await settle()
        assert len(wire.hedge) == 1, (strategy._fault, wire.unexpected)
        child = wire.hedge[0]
        assert child["symbol"] == PAIR and child["type"] == "limit" and not child.get("postOnly")
        assert child["side"] == ("sell" if side == "BUY" else "buy")
        assert D(child["size"]) == abs(signed)
        assert D(child["price"]) == (D("1999.90") if side == "BUY" else D("2000.10"))
        tick(strategy, 104)
        await settle()
        assert len(wire.hedge) == 1
        assert len(wire.cancels) == 1  # Opposite maker order drained.
        assert not wire.unexpected, wire.unexpected
        if reject:
            assert strategy._journal.halt_reason(), "failed hedge did not halt"
            assert strategy._journal.snapshot(PAIR, D(2000)).net_position == signed
            assert strategy._journal.get_order(child["clientOid"]).exchange_id is None
        else:
            assert not strategy._fault, strategy._fault
            await complete(hedge, child["clientOid"], 104)
            snapshot = strategy._journal.snapshot(PAIR, D(2000))
            assert snapshot.net_position == 0 and snapshot.hedge_position == -signed
            assert not strategy._journal.active_orders(), strategy._journal.active_orders()


def load_strategy():
    root = Path(__file__).resolve().parents[2]
    spec = spec_from_file_location("pg_live_mm", root / "scripts/pg_live_mm.py")
    adapter = module_from_spec(spec)
    spec.loader.exec_module(adapter)
    settings = yaml.safe_load((root / "conf/scripts/pg_live_mm.yml").read_text())
    return adapter, settings


async def main():
    adapter, settings = load_strategy()
    try:
        await scenario(adapter, settings, "SELL")
        await scenario(adapter, settings, "BUY")
        await scenario(adapter, settings, "SELL", reject=True)
        await scenario(adapter, settings, "BUY", unmanaged_venue="binance")
        await scenario(adapter, settings, "SELL", unmanaged_venue="kucoin")
    finally:
        await ConnectionsFactory().close()
    print("Verified signed Binance maker and KuCoin hedge requests, both directions, duplicate suppression, rejection halt, and startup unmanaged-order guard.")


if __name__ == "__main__":
    asyncio.run(main())
