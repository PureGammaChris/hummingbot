"""Run inside the pinned Hummingbot image. Exercise its Cython paper exchange offline."""

import asyncio
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

import yaml
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.test_support.mock_paper_exchange import MockPaperExchange
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent, OrderBookTradeEvent
from hummingbot.core.clock import Clock
from hummingbot.core.clock_mode import ClockMode
from hummingbot.core.data_type.order_book_row import OrderBookRow
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
spec = spec_from_file_location("pg_paper_mm", ROOT / "scripts/pg_paper_mm.py")
adapter = module_from_spec(spec)
spec.loader.exec_module(adapter)


async def main():
    settings = yaml.safe_load((ROOT / "conf/scripts/pg_paper_mm.yml").read_text())
    for invalid in ({"exchange": "binance"}, {"controllers_config": ["other.yml"]}):
        try:
            adapter.PGPaperConfig(**(settings | invalid))
        except ValidationError:
            continue
        raise AssertionError("paper connector and controller isolation checks failed")

    config = adapter.PGPaperConfig(**settings)
    pair = config.trading_pair
    venue = MockPaperExchange(TradeFeeSchema(
        maker_percent_fee_decimal=Decimal("0.001"), buy_percent_fee_deducted_from_returns=True))
    fills = EventLogger()
    venue.add_listener(MarketEvent.OrderFilled, fills)
    venue.set_balanced_order_book(pair, 2000, 1995, 2005, 1, 5)
    venue.set_balance("ETH", Decimal("1"))
    venue.set_balance("USDT", Decimal("1000"))
    adapter.PGPaperMM.init_markets(config)
    assert adapter.PGPaperMM.markets == {config.exchange: {pair}}
    # The standalone test has no terminal app or MarketsRecorder database.
    with patch.object(MarketsRecorder, "get_instance"), patch.object(adapter.PGPaperMM, "start"):
        strategy = adapter.PGPaperMM({config.exchange: venue}, config)
        clock = Clock(ClockMode.BACKTEST, 1, 100, 130)
        clock.add_iterator(venue)
        clock.add_iterator(strategy)
        clock.backtest_til(102)
        assert not venue.limit_orders
        book = venue.get_order_book(pair)
        book.apply_diffs([OrderBookRow(1999.5, 5, 2)], [], 2)
        clock.backtest_til(103)
        assert len(venue.limit_orders) == config.quote_model.levels * 2
        initial_ids = {order.client_order_id for order in venue.limit_orders}
        clock.backtest_til(104)
        assert {order.client_order_id for order in venue.limit_orders} == initial_ids
        best_bid = max(order.price for order in venue.limit_orders if order.is_buy)
        venue.match_trade_to_limit_orders(OrderBookTradeEvent(
            pair, 104, TradeType.SELL, best_bid - Decimal("0.01"), Decimal("1")))
        assert len(fills.event_log) == 1 and not strategy._receipt_error
        receipt = fills.event_log[0]
        journal = strategy._ledger.snapshot(pair, Decimal("2000"), require_activity=True)
        assert journal.maker_position == venue.get_balance("ETH") - 1
        assert journal.cash == venue.get_balance("USDT") - 1000
        assert journal.fees == receipt.amount * receipt.price * Decimal("0.001")
        strategy.did_fill_order(receipt)
        assert journal == strategy._ledger.snapshot(pair, Decimal("2000"))
        clock.backtest_til(108)
        assert not venue.limit_orders
        venue.set_balance("ETH", Decimal("1.5"))
        book.apply_diffs([OrderBookRow(1999.5, 5, 3)], [], 3)
        clock.backtest_til(109)
        assert venue.limit_orders and all(not order.is_buy for order in venue.limit_orders)
        strategy.did_fill_order(receipt._replace(exchange_trade_id=""))
        clock.backtest_til(110)
        assert strategy._receipt_error and not venue.limit_orders
        strategy._ledger.close()
    print("Verified paper order lifecycle, fee-adjusted ledger, duplicate receipts and reconciliation halt.")


if __name__ == "__main__":
    asyncio.run(main())
