"""Hummingbot v2.18 Strategy V2 script for the Binance spot paper connector."""

from collections import Counter
from decimal import Decimal
from itertools import islice
from pathlib import Path
from uuid import uuid4
from typing import Literal

from pydantic import Field, field_validator

from hummingbot import data_path
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.data_type.common import MarketDict, OrderType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from pgmm.ledger import Fill, Ledger
from pgmm.quotes import BookSnapshot, QuoteConfig, make_quotes


class PGPaperConfig(StrategyV2ConfigBase):
    script_file_name: Literal["pg_paper_mm.py"] = "pg_paper_mm.py"
    exchange: Literal["binance_paper_trade"] = "binance_paper_trade"
    trading_pair: str = Field(default="ETH-USDT", pattern=r"^[A-Z0-9]+-[A-Z0-9]+$")
    refresh_seconds: int = Field(default=5, ge=1)
    quote_model: QuoteConfig = Field(default_factory=lambda: QuoteConfig(target_inventory=Decimal("1")))

    @field_validator("controllers_config")
    @classmethod
    def paper_script_only(cls, value):
        if value:
            raise ValueError("this paper strategy runs its own quoting loop")
        return value

    def update_markets(self, markets: MarketDict) -> MarketDict:
        markets[self.exchange] = {self.trading_pair}
        return markets


class PGPaperMM(StrategyV2Base):
    def __init__(self, connectors, config: PGPaperConfig):
        if set(connectors) != {config.exchange} or not isinstance(connectors[config.exchange], PaperTradeExchange):
            raise ValueError("PGPaperMM requires a Hummingbot PaperTradeExchange")
        super().__init__(connectors, config)
        self._config_pg = config
        self._venue = connectors[config.exchange]
        self._pair = config.trading_pair
        self._base, self._quote = split_hb_trading_pair(self._pair)
        self._cursor = None
        self._observed_ms = None
        self._next_refresh_ms = 0
        self._journal_path = Path(data_path()) / f"pg-paper-{uuid4().hex}.sqlite3"
        self._ledger = Ledger(self._journal_path)
        self._receipt_error = ""
        self.logger().info("PG paper execution journal %s", self._journal_path)

    def _snapshot(self, now_ms):
        book = self._venue.get_order_book(self._pair)
        cursor = max(book.snapshot_uid, book.last_diff_uid)
        if self._cursor is None or cursor < self._cursor:
            self._observed_ms = None
        elif cursor > self._cursor:
            self._observed_ms = now_ms
        self._cursor = cursor
        if self._observed_ms is None:
            return None

        def levels(entries):
            return tuple((Decimal(str(row.price)), Decimal(str(row.amount))) for row in islice(entries, 8))

        return BookSnapshot(self._observed_ms, cursor, levels(book.bid_entries()), levels(book.ask_entries()))

    def _targets(self, now_ms):
        if not self._venue.ready:
            self._cursor = self._observed_ms = None
            return []
        snapshot = self._snapshot(now_ms)
        if snapshot is None:
            return []
        model = self._config_pg.quote_model
        inventory = self._venue.get_balance(self._base)
        candidates = []
        for quote in make_quotes(snapshot, inventory, now_ms, model):
            price = self._venue.quantize_order_price(self._pair, quote.price)
            amount = self._venue.quantize_order_amount(self._pair, quote.quantity)
            if amount <= 0 or amount < model.min_quantity or amount * price < model.min_notional:
                continue
            buy = quote.side == "buy"
            if (buy and price >= snapshot.asks[0][0]) or (not buy and price <= snapshot.bids[0][0]):
                continue
            candidates.append(OrderCandidate(
                trading_pair=self._pair, is_maker=True, order_type=OrderType.LIMIT,
                order_side=TradeType.BUY if buy else TradeType.SELL, amount=amount, price=price,
            ))
        return candidates

    def _fee_amounts(self, event):
        fee = event.trade_fee
        buy = event.trade_type == TradeType.BUY
        totals = {self._base: Decimal(0), self._quote: Decimal(0)}
        if fee.percent:
            if isinstance(fee, DeductedFromReturnsTradeFee):
                token = self._base if buy else self._quote
            elif isinstance(fee, AddedToCostTradeFee):
                token = self._quote if buy else self._base
            else:
                raise ValueError("unknown percentage fee convention")
            token = fee.percent_token or token
            units = event.amount if token == self._base else event.amount * event.price
            totals[token] += units * fee.percent
        for flat in fee.flat_fees:
            totals[flat.token] += flat.amount
        return totals[self._base], totals[self._quote]

    def did_fill_order(self, event):
        if event.trading_pair != self._pair:
            return
        try:
            if not event.exchange_trade_id or not event.order_id or event.trade_type not in (TradeType.BUY, TradeType.SELL):
                raise ValueError("missing stable fill identity or side")
            trade_id = f"{event.order_id}/{event.exchange_trade_id}"
            venue = self._config_pg.exchange
            timestamp = int(event.timestamp * 1000)
            mid = self._ledger.fill_mid(venue, self._pair, trade_id)
            if mid is None:
                book = self._snapshot(timestamp)
                if (book is None or not book.valid()
                        or not 0 <= timestamp - book.timestamp_ms <= self._config_pg.quote_model.max_age_ms):
                    raise ValueError("fresh reference mid unavailable for receipt")
                mid = book.mid
            base_fee, quote_fee = self._fee_amounts(event)
            buy = event.trade_type == TradeType.BUY
            # Book the actual net base delta. Convert base fees at the fill price so
            # signed quote cash and mark-to-market equity both match wallet changes.
            quantity = event.amount - base_fee if buy else event.amount + base_fee
            self._ledger.record_fill(Fill(
                venue=venue, trade_id=trade_id, symbol=self._pair, role="maker",
                side="buy" if buy else "sell", quantity=quantity.normalize(), price=event.price.normalize(),
                mid=mid.normalize(), fee=(quote_fee + base_fee * event.price).normalize(),
                timestamp_ms=timestamp,
            ))
        except Exception as exc:
            # The paper connector emits fills synchronously inside its matching
            # loop. Cancel on the next tick to avoid mutating that iterator.
            self._receipt_error = f"{event.order_id}: {exc}"
            self.logger().exception("Halted paper quoting; reconcile receipt %s", self._receipt_error)

    def format_status(self):
        return (f"{super().format_status()}\nPG journal {self._journal_path}\n"
                f"Receipt reconciliation: {self._receipt_error or 'OK'}")

    async def on_stop(self):
        try:
            await super().on_stop()
        finally:
            self._ledger.close()

    def on_tick(self):
        now_ms = int(self.current_timestamp * 1000)
        exchange = self._config_pg.exchange
        active = [order for order in self.get_active_orders(exchange) if order.trading_pair == self._pair]
        try:
            targets = [] if self._receipt_error else self._targets(now_ms)
        except (ArithmeticError, ValueError, KeyError, RuntimeError):
            self.logger().exception("Paper market data unavailable; withdrawing quotes")
            targets = []

        current = Counter((order.is_buy, order.price, order.quantity) for order in active)
        desired = Counter((order.order_side == TradeType.BUY, order.price, order.amount) for order in targets)
        if current == desired:
            return
        # Remove excessive exposure immediately, even between scheduled reprices.
        def totals(items, buy):
            return sum(size * count for (is_buy, _, size), count in items.items() if is_buy == buy)

        over_limit = any(totals(current, side) > totals(desired, side) for side in (True, False))
        if now_ms < self._next_refresh_ms and not over_limit:
            return
        if active:
            for order in active:
                self.cancel(exchange, self._pair, order.client_order_id)
            return  # Re-read balances and active orders after cancellation.
        self._next_refresh_ms = now_ms + self._config_pg.refresh_seconds * 1000
        for order in self._venue.budget_checker.adjust_candidates(targets, all_or_none=True):
            if order.amount > 0:
                submit = self.buy if order.order_side == TradeType.BUY else self.sell
                submit(exchange, self._pair, order.amount, order.order_type, order.price)
