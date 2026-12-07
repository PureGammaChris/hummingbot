"""Exercise private execution hooks and cancel/fill ordering in the pinned offline runtime.

SyntheticPrivateMaker is test-only. Its transport borrows Binance's request format.
Its authenticated private-order answers and stream timing are controlled by the test.
"""

import asyncio
import sqlite3
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch
from urllib.parse import urlsplit

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.event.events import MarketEvent, SellOrderCompletedEvent

from live_smoke import (
    D, PAIR, BinanceExchange, ConnectionsFactory, HummingbotLogger, KucoinExchange,
    MarketsRecorder, OfflineTransport, RESTConnection, Response, complete, load_strategy, provision, settle, tick,
)


class SyntheticPrivateMaker(BinanceExchange):
    pg_execution_environment = "live"
    pg_post_only_supported = True

    @property
    def name(self):
        return "synthetic_private"

    def __init__(self):
        super().__init__("fixture", "fixture", trading_pairs=[PAIR])
        self.startup_probes = []
        self.cancel_probes = []
        self.terminal_matches = {}
        self.has_open_orders = False

    async def pg_confirm_no_open_orders(self, pair):
        self.startup_probes.append(pair)
        return not self.has_open_orders

    async def pg_confirm_cancel_quantity(self, order):
        # An operator-supplied private connector would query its authenticated
        # terminal-order endpoint. Values here represent the independent venue view.
        assert order.venue == self.name and order.symbol == PAIR and order.exchange_id
        self.cancel_probes.append(order.client_id)
        return self.terminal_matches[order.client_id]


class GatewayTransport(OfflineTransport):
    def __init__(self):
        super().__init__()
        self.kucoin_status = {}
        self.kucoin_status_reads = []

    async def call(self, request):
        url = urlsplit(request.url)
        if (request.method.name == "GET" and url.hostname == "api.kucoin.com"
                and url.path.startswith("/api/v1/orders/")):
            assert request.headers["KC-API-SIGN"]
            exchange_id = url.path.rsplit("/", 1)[-1]
            self.kucoin_status_reads.append(exchange_id)
            return Response({"code": "200000", "data": self.kucoin_status[exchange_id]})
        return await super().call(request)


@dataclass
class Session:
    strategy: object
    maker: SyntheticPrivateMaker
    hedge: KucoinExchange
    wire: GatewayTransport

    def maker_id(self, side):
        order, = [row for row in self.wire.maker if row["side"] == side]
        return order["newClientOrderId"]

    async def step(self, ts):
        tick(self.strategy, ts, update_books=True)
        await settle()

    def snapshot(self):
        return self.strategy._journal.snapshot(PAIR, D(2000))

    def assert_hedges(self, expected):
        actual = [(row["side"], D(row["size"])) for row in self.wire.hedge]
        assert actual == expected, (actual, expected, self.strategy._fault)


@asynccontextmanager
async def session(adapter, settings, *, target="1", has_open_orders=False, defer_first_quotes=False):
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        # Supply the fixture's trading-fee metadata through Hummingbot's own registry.
        registry = AllConnectorSettings.get_connector_settings()
        stack.enter_context(patch.dict(registry, {"synthetic_private": registry["binance"]}))
        maker = SyntheticPrivateMaker()
        maker.has_open_orders = has_open_orders
        hedge = KucoinExchange("fixture", "fixture", "fixture", trading_pairs=[PAIR])
        provision(maker, "ETHUSDT")
        provision(hedge, PAIR)
        wire = GatewayTransport()
        for cls in (SyntheticPrivateMaker, KucoinExchange):
            stack.enter_context(patch.object(cls, "ready", new_callable=PropertyMock, return_value=True))
        stack.enter_context(patch.object(adapter, "data_path", return_value=tmp))
        stack.enter_context(patch.object(MarketsRecorder, "get_instance"))
        stack.enter_context(patch.object(HummingbotLogger, "is_testing_mode", return_value=True))
        stack.enter_context(patch.object(RESTConnection, "call", new=wire.call))
        config = adapter.PGLiveConfig(**dict(settings, enabled=True, maker_connector=maker.name,
                                            maker_target_base=target, ack_timeout_seconds=1))
        strategy = adapter.PGLiveMM({maker.name: maker, "kucoin": hedge}, config)
        stack.callback(strategy._journal.close)
        stack.callback(strategy.listen_to_executor_actions_task.cancel)
        rig = Session(strategy, maker, hedge, wire)
        await rig.step(100)
        if not defer_first_quotes:
            await rig.step(101)
        assert maker.startup_probes == [PAIR] and wire.startup_queries == ["kucoin"]
        if not has_open_orders and not defer_first_quotes:
            assert len(wire.maker) == 2 and not strategy._fault, strategy._fault
            assert all(order["type"] == "LIMIT_MAKER" for order in wire.maker)
        try:
            yield rig
            assert not wire.unexpected, wire.unexpected
        finally:
            for task in tuple(strategy._terminal_tasks.values()):
                task.cancel()
            await settle()


def stream_match(venue, client_id, quantity, trade_id, *, fee=None):
    # A cancel ACK moves the order to the connector's recently-closed cache.
    # Private/user-stream executions may arrive there before or after the REST check.
    order = venue._order_tracker.all_fillable_orders[client_id]
    update = TradeUpdate(
        trade_id=trade_id, client_order_id=client_id, exchange_order_id=order.exchange_order_id,
        trading_pair=PAIR, fill_timestamp=venue.current_timestamp, fill_price=order.price,
        fill_base_amount=quantity, fill_quote_amount=quantity * order.price, fee=fee or AddedToCostTradeFee(),
    )
    venue._order_tracker.process_trade_update(update)
    venue._order_tracker.process_trade_update(update)


async def invalidated_before_dispatch(adapter, settings):
    async with session(adapter, settings, defer_first_quotes=True) as rig:
        tick(rig.strategy, 101, update_books=True)
        reserved = rig.strategy._journal.active_orders()
        assert len(reserved) == 2 and all(order.status == "pending" for order in reserved)
        assert not rig.wire.maker and not rig.maker.in_flight_orders
        # No await between reservation and operator stop: both sends are still queued locally.
        (Path(rig.strategy._db_path).parent / "STOP_PG_LIVE").touch()
        await settle()
        for order in reserved:
            final = rig.strategy._journal.get_order(order.client_id)
            assert final.status == "rejected" and final.exchange_id is None and not final.filled_quantity
        assert not rig.strategy._journal.active_orders() and not rig.maker.in_flight_orders
        uri = rig.strategy._db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as reopened:
            proven_local = {row[0] for row in reopened.execute("SELECT client_id FROM live_unsent")}
            assert proven_local == {order.client_id for order in reserved}
        await rig.step(102)
        assert not rig.wire.maker and not rig.wire.hedge and not rig.wire.cancels
        assert rig.strategy._journal.halt_reason()


def replace_book(venue, bid, ask):
    book = venue.get_order_book(PAIR)
    seq = max(book.snapshot_uid, book.last_diff_uid) + 1
    book.apply_snapshot([OrderBookRow(bid, 4, seq)], [OrderBookRow(ask, 4, seq)], seq)


async def repriced_before_dispatch(adapter, settings):
    async with session(adapter, settings, defer_first_quotes=True) as rig:
        tick(rig.strategy, 101, update_books=True)
        old_bid, = [order for order in rig.strategy._journal.active_orders() if order.side == "buy"]
        # The native hedge feed moves after order-ID reservation but before connector handoff.
        replace_book(rig.hedge, 1899.90, 1900.10)
        await settle()
        assert rig.strategy._journal.get_order(old_bid.client_id).status == "rejected"
        assert not any(row["newClientOrderId"] == old_bid.client_id for row in rig.wire.maker)
        assert [row["side"] for row in rig.wire.maker] == ["SELL"]
        tick(rig.strategy, 102)
        await settle()
        new_bid, = [row for row in rig.wire.maker if row["side"] == "BUY"]
        assert D(new_bid["price"]) < D("1899.90") < old_bid.price

    async with session(adapter, settings) as rig:
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        await complete(rig.maker, sell, 101)
        rig.maker.terminal_matches[buy] = D(0)
        await rig.step(102)  # Verify withdrawal of the outstanding maker bid.
        tick(rig.strategy, 103, update_books=True)
        old_child, = [order for order in rig.strategy._journal.active_orders() if order.role == "hedge"]
        replace_book(rig.hedge, 2099.90, 2100.10)
        await settle()
        assert rig.strategy._journal.get_order(old_child.client_id).status == "rejected"
        rig.assert_hedges([])
        tick(rig.strategy, 104)
        await settle()
        rig.assert_hedges([("buy", old_child.quantity)])
        assert D(rig.wire.hedge[0]["price"]) == D("2100.10") > old_child.price


async def partial_and_opposite_fill(adapter, settings):
    # Near the long maker limit, the buy order is .003 and the sell order .010.
    async with session(adapter, settings, target=".70301") as rig:
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        assert {row["side"]: D(row["quantity"]) for row in rig.wire.maker} == {"BUY": D(".003"), "SELL": D(".010")}
        stream_match(rig.maker, sell, D(".008"), "maker-sell-1")
        rig.maker.terminal_matches = {sell: D(".008"), buy: D(".002")}
        await rig.step(102)
        assert set(rig.maker.cancel_probes) == {sell, buy}
        # If the entire opposite order fills, at least .005 still needs to be bought.
        rig.assert_hedges([("buy", D(".005"))])
        first = rig.wire.hedge[0]["clientOid"]
        assert not rig.strategy._fault
        assert rig.strategy._journal.get_order(buy).status == "open"
        stream_match(rig.hedge, first, D(".002"), "first-child-partial")
        stream_match(rig.maker, buy, D(".002"), "maker-buy-delayed")
        await settle()
        assert rig.strategy._journal.get_order(buy).status == "cancelled"
        assert rig.snapshot().net_position == D("-.004")
        await rig.step(103)
        rig.assert_hedges([("buy", D(".005"))])
        stream_match(rig.hedge, first, D(".003"), "first-child-final")
        order = rig.hedge.in_flight_orders[first]
        await rig.hedge._order_tracker.process_order_update(
            OrderUpdate(PAIR, 103, OrderState.FILLED, first, order.exchange_order_id)
        )
        await rig.step(104)
        await rig.step(104)
        rig.assert_hedges([("buy", D(".005")), ("buy", D(".001"))])
        await complete(rig.hedge, rig.wire.hedge[1]["clientOid"], 104, trade_id="second-child")
        assert rig.snapshot().net_position == 0
        assert not rig.strategy._journal.active_orders() and not rig.strategy._fault


async def zero_dust_fee_reserve(adapter, settings):
    async with session(adapter, dict(settings, hedge_dust_base="0"), target=".70301") as rig:
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        stream_match(rig.maker, sell, D(".008"), "zero-dust")
        rig.maker.terminal_matches = {sell: D(".008"), buy: D(0)}
        await rig.step(102)
        # After allowing for both fee legs and a possible .003 buy, the .005
        # gross residual lies below five executable lots under the zero-dust policy.
        rig.assert_hedges([("buy", D(".004"))])
        assert not rig.strategy._fault


async def missing_late_receipt(adapter, settings):
    async with session(adapter, settings) as rig:
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        stream_match(rig.maker, sell, D(".004"), "observed")
        rig.maker.terminal_matches = {sell: D(".004"), buy: D(".002")}
        await rig.step(102)
        rig.assert_hedges([])
        assert not rig.strategy._fault and rig.strategy._journal.get_order(buy).status == "open"
        # The native monotonic acknowledgement timeout is one second in this fixture.
        await asyncio.wait_for(asyncio.gather(*tuple(rig.strategy._terminal_tasks.values())), timeout=3)
        assert rig.strategy._journal.halt_reason()
        stream_match(rig.maker, buy, D(".002"), "after-timeout")
        await rig.step(103)
        rig.assert_hedges([])
        assert rig.snapshot().net_position == D("-.002")
        assert len(rig.wire.maker) == 2


async def resize_open_child(adapter, settings):
    async with session(adapter, settings) as rig:
        # Fine lot precision makes the small base fee executable on the replacement.
        rig.hedge.trading_rules[PAIR].min_base_amount_increment = D(".000001")
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        stream_match(rig.maker, buy, D(".008"), "maker-long")
        rig.maker.terminal_matches = {sell: D(0), buy: D(".008")}
        await rig.step(102)
        await rig.step(102)
        rig.assert_hedges([("sell", D(".008"))])
        cid = rig.wire.hedge[0]["clientOid"]
        exchange_id = rig.hedge.in_flight_orders[cid].exchange_order_id
        rig.wire.kucoin_status[exchange_id] = {
            "id": exchange_id, "clientOid": cid, "symbol": PAIR, "side": "sell",
            "size": ".008", "dealSize": ".004", "isActive": False, "cancelExist": True,
        }
        fee = AddedToCostTradeFee(flat_fees=[TokenAmount("ETH", D(".000003"))])
        stream_match(rig.hedge, cid, D(".003"), "external-partial", fee=fee)
        # Remaining sell quantity .005 is larger than net long .004997 after the base fee.
        # Cancel and await the venue's final execution without submitting a new child.
        await settle()
        assert rig.snapshot().net_position == D(".004997")
        await rig.step(103)
        assert rig.wire.cancels.count(exchange_id) == 1
        assert rig.wire.kucoin_status_reads == [exchange_id]
        rig.assert_hedges([("sell", D(".008"))])
        stream_match(rig.hedge, cid, D(".001"), "external-late")
        await settle()
        assert rig.strategy._journal.get_order(cid).status == "cancelled"
        await rig.step(104)
        await rig.step(104)
        rig.assert_hedges([("sell", D(".008")), ("sell", D(".003997"))])
        assert rig.wire.cancels.count(exchange_id) == 1
        await complete(rig.hedge, rig.wire.hedge[-1]["clientOid"], 104, trade_id="replacement")
        assert rig.snapshot().net_position == 0 and not rig.strategy._fault


async def post_cutoff_execution(adapter, settings):
    async with session(adapter, settings) as rig:
        sell, buy = rig.maker_id("SELL"), rig.maker_id("BUY")
        stream_match(rig.maker, sell, D(".004"), "before-cutoff")
        rig.maker.terminal_matches = {sell: D(".004"), buy: D(0)}
        await rig.step(102)
        assert rig.strategy._journal.get_order(sell).status == "cancelled"
        assert not rig.strategy._journal.halt_reason()
        stream_match(rig.maker, sell, D(".001"), "contradicts-cutoff")
        assert rig.strategy._journal.halt_reason()
        assert rig.snapshot().maker_position == D("-.005")
        await rig.step(103)
        rig.assert_hedges([])


async def invalid_completion(adapter, settings, *, full=False):
    async with session(adapter, settings) as rig:
        sell = rig.maker_id("SELL")
        matched = D(".01") if full else D(".004")
        stream_match(rig.maker, sell, matched, "completion-case")
        reported = D(".003") if full else D(".01")
        native = rig.maker.in_flight_orders[sell]
        # A connector declares completion too early, or contradicts the full execution.
        rig.maker.trigger_event(
            MarketEvent.SellOrderCompleted,
            SellOrderCompletedEvent(101, sell, "ETH", "USDT", reported,
                                    reported * native.price, OrderType.LIMIT_MAKER, native.exchange_order_id),
        )
        assert rig.strategy._journal.halt_reason()
        assert rig.strategy._journal.get_order(sell).filled_quantity == matched
        assert rig.snapshot().net_position == -matched
        rig.assert_hedges([])


async def main():
    adapter, settings = load_strategy()
    try:
        async with session(adapter, settings, has_open_orders=True) as rig:
            assert rig.strategy._journal.halt_reason() and not rig.wire.maker and not rig.wire.hedge
        await invalidated_before_dispatch(adapter, settings)
        await repriced_before_dispatch(adapter, settings)
        await partial_and_opposite_fill(adapter, settings)
        await zero_dust_fee_reserve(adapter, settings)
        await resize_open_child(adapter, settings)
        await missing_late_receipt(adapter, settings)
        await post_cutoff_execution(adapter, settings)
        await invalid_completion(adapter, settings)
        await invalid_completion(adapter, settings, full=True)
    finally:
        await ConnectionsFactory().close()
    print("Verified synthetic private hooks, partial executions, delayed cancel receipts, hedge sizing and timeout halt.")


if __name__ == "__main__":
    asyncio.run(main())
