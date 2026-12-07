"""Two-venue spot maker with durable order identity on Hummingbot v2.18.0."""

import asyncio
import time
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import islice
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from hummingbot import data_path
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.utils import get_new_client_order_id, split_hb_trading_pair
from hummingbot.core.data_type.common import MarketDict, OrderType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from pgmm.ledger import Fill
from pgmm.live_audit_gate import LiveAccountGate
from pgmm.live_fill_time import native_execution_time_ms
from pgmm.live_health import LiveHealth
from pgmm.live_terminal import confirm_clear_open_orders, confirmed_cancel_quantity
from pgmm.live_hedge import plan_child
from pgmm.live_hedge_policy import LiveHedgeRetention, cap_target, hedge_target, maker_capacity
from pgmm.live_journal import LiveJournal
from pgmm.live_topology import state_directory, validate_pair, validate_session
from pgmm.quotes import BookSnapshot, QuoteConfig, make_quotes
from pgmm.volatility import RollingVolatility


D = Decimal
BPS = D(10000)
EVIDENCE_DIR = Path("/run/pg-account-evidence")


class PGLiveConfig(StrategyV2ConfigBase):
    script_file_name: Literal["pg_live_mm.py"] = "pg_live_mm.py"
    enabled: bool = False
    maker_connector: str = Field(default="binance", pattern=r"^[a-z][a-z0-9_]*$")
    hedge_connector: str = Field(default="kucoin", pattern=r"^[a-z][a-z0-9_]*$")
    execution_environment: Literal["uat", "live"] = "live"
    trading_pair: str = Field(default="ETH-USDT", pattern=r"^[A-Z0-9]+-[A-Z0-9]+$")
    account_scope: str = Field(default="pg-primary", pattern=r"^[a-z0-9-]{1,40}$")
    account_audit_required: bool = False
    account_snapshot_file: str = Field(default="pg-account-snapshot.json", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.json$")
    account_snapshot_max_age_seconds: int = Field(default=60, ge=1)
    account_snapshot_settlement_grace_seconds: int = Field(default=2, ge=0)
    maker_subaccount: str | None = Field(default=None, min_length=1, max_length=160)
    hedge_subaccount: str | None = Field(default=None, min_length=1, max_length=160)
    account_base_tolerance: Decimal = Field(default=D(0), ge=0)
    account_quote_tolerance: Decimal = Field(default=D(0), ge=0)
    maker_target_base: Decimal = Field(default=D("1"), ge=0)
    max_maker_deviation: Decimal = Field(default=D("0.3"), gt=0)
    quote_amount: Decimal = Field(default=D("0.01"), gt=0)
    max_net_base: Decimal = Field(default=D("0.03"), gt=0)
    max_order_notional: Decimal = Field(default=D("100"), gt=0)
    max_session_loss: Decimal = Field(default=D("10"), gt=0)
    hedge_retention: LiveHedgeRetention | None = None
    hedge_dust_base: Decimal = Field(default=D("0.0001"), ge=0)
    maker_fee_bps: Decimal = Field(default=D("10"), ge=0, lt=1000)
    hedge_fee_bps: Decimal = Field(default=D("15"), ge=0, lt=1000)
    hedge_slippage_bps: Decimal = Field(default=D("25"), gt=0, lt=1000)
    min_edge_bps: Decimal = Field(default=D("5"), ge=0, lt=1000)
    volatility_window_seconds: int = Field(default=60, ge=1)
    max_age_seconds: int = Field(default=5, ge=1)
    quote_refresh_seconds: int = Field(default=10, ge=1)
    hedge_timeout_seconds: int = Field(default=5, ge=1)
    max_exposure_seconds: int = Field(default=60, ge=1)
    resume_max_age_seconds: int = Field(default=300, ge=1)
    ack_timeout_seconds: int = Field(default=20, ge=1)
    quote_model: QuoteConfig = Field(default_factory=QuoteConfig)

    @field_validator("controllers_config")
    @classmethod
    def no_controllers(cls, names):
        if names:
            raise ValueError("PG live strategy manages its own orders")
        return names

    @model_validator(mode="after")
    def validate_limits(self):
        validate_pair(self.execution_environment, self.maker_connector, self.hedge_connector)
        if self.account_audit_required:
            if not all(s and s.strip() == s for s in (self.maker_subaccount, self.hedge_subaccount)):
                raise ValueError("account audit requires explicit dedicated maker and hedge subaccounts")
            if self.account_snapshot_settlement_grace_seconds >= self.account_snapshot_max_age_seconds:
                raise ValueError("account settlement grace must be shorter than the freshness limit")
        if self.hedge_retention is not None:
            self.hedge_retention.validate_limits(dust=self.hedge_dust_base, hard_limit=self.max_net_base,
                                                 hard_timeout_ms=self.max_exposure_seconds * 1000)
        if self.hedge_dust_base >= self.max_net_base or self.quote_amount > self.max_net_base:
            raise ValueError("inventory limits must accommodate a quote and exceed hedge dust")
        return self

    def update_markets(self, markets: MarketDict) -> MarketDict:
        for venue in (self.maker_connector, self.hedge_connector):
            markets[venue] = {self.trading_pair}
        return markets


class PGLiveMM(StrategyV2Base):
    def __init__(self, connectors, config: PGLiveConfig):
        roles = {config.maker_connector: OrderType.LIMIT_MAKER, config.hedge_connector: OrderType.LIMIT}
        if set(connectors) != roles.keys():
            raise ValueError("live strategy requires exactly its two configured venues")
        for name, required in roles.items():
            venue = connectors[name]
            if (not isinstance(venue, ExchangePyBase) or venue.name != name
                    or required not in venue.supported_order_types()):
                raise ValueError(f"{name} requires a native spot connector supporting {required.name}")
            role = "maker" if name == config.maker_connector else "hedge"
            validate_session(venue, config.execution_environment, role)
        self._pair = config.trading_pair
        self._base, self._quote = split_hb_trading_pair(self._pair)
        self._maker, self._hedge = config.maker_connector, config.hedge_connector
        self._dir = state_directory(Path(data_path()), config.execution_environment)
        self._dir.mkdir(exist_ok=True)
        stem = f"pg-{config.account_scope}-{self._maker}-{self._hedge}-{self._pair}"
        self._db_path = self._dir / f"{stem}.sqlite3"
        self._journal = LiveJournal(self._db_path)
        self._health = LiveHealth(self._dir / f"{stem}.health.json")
        self._audit = None
        if config.account_audit_required:
            options = dict(symbol=self._pair, maker_venue=self._maker, maker_subaccount=config.maker_subaccount,
                           hedge_venue=self._hedge, hedge_subaccount=config.hedge_subaccount,
                           max_age_ms=1000 * config.account_snapshot_max_age_seconds,
                           settlement_grace_ms=1000 * config.account_snapshot_settlement_grace_seconds,
                           base_tolerance=config.account_base_tolerance, quote_tolerance=config.account_quote_tolerance)
            self._audit = LiveAccountGate(self._db_path, EVIDENCE_DIR / config.account_snapshot_file,
                                          options, self._account_break, self._audit_updated)
            prior_halt = self._journal.halt_reason() or ""
            if prior_halt.startswith("account audit discrepancy:"):
                self._audit.state = "mismatch"
                self._audit.reason = prior_halt
        self._fresh = set()
        self._terminal_tasks = {}
        self._fill_notifications = {}
        self._unconfirmed_hedges = set()
        self._submit_tasks = set()
        self._last_clock_tick = 0.0
        self._audit_wakeup = None
        self._startup_task = None
        self._startup_clear = False
        self._volatility = RollingVolatility(config.volatility_window_seconds * 1000)
        self._net = None
        self._exposure_since = None
        self._inherited_exposure = False
        self._hedge_tier = None
        self._stopping = False
        self._closed = False
        self._observed = {}
        self._cancelled_at = {}
        self._pre_ack_cancel = set()
        self._owned_ids = {order.client_id for order in self._journal.active_orders(self._pair)}
        self._fault = ""
        if self._journal.active_orders():
            self._halt("unresolved order intent at startup; reconcile both venues before resuming")
        try:
            super().__init__(connectors, config)
        except BaseException:
            self._health.close()
            self._journal.close()
            raise

    def _halt(self, reason):
        if not self._fault:
            reason = str(reason).strip() or "unknown trading fault"
            self._fault = reason
            self.logger().error("PG trading halted: %s", reason)
            try:
                self._journal.halt(reason)
            except Exception:
                self.logger().exception("Could not persist halt; verify the journal volume and venue state")

    def _account_break(self, reason):
        self._halt(f"account audit discrepancy: {reason}")
        if self.config.enabled and not self._closed:
            for order in self._journal.active_orders(self._pair):
                self._cancel(order, int(self.current_timestamp * 1000))

    def _audit_updated(self):
        # A producer may publish before every regular tick. Re-evaluate once
        # on verification so valid evidence can authorize the current decision.
        if self._audit_wakeup is None and not self._closed and not self._stopping and self.config.enabled:
            self._audit_wakeup = asyncio.get_running_loop().call_soon(self._resume_after_audit)

    def _resume_after_audit(self):
        self._audit_wakeup = None
        if self._closed or self._stopping:
            return
        if time.monotonic() - self._last_clock_tick < 1 and self.config.enabled:
            self._decide()
        elif self.config.enabled and not self._audit.allows():
            for order in self._journal.active_orders(self._pair):
                self._cancel(order, int(self.current_timestamp * 1000))

    def _book(self, name, now_ms):
        native = self.connectors[name].get_order_book(self._pair)
        sequence = max(native.snapshot_uid, native.last_diff_uid)
        previous, observed = self._observed.get(name, (None, None))
        if previous is None or sequence < previous:
            observed = None
        elif sequence > previous:
            observed = now_ms
        self._observed[name] = (sequence, observed)
        if observed is None or not 0 <= now_ms - observed <= 1000 * self.config.max_age_seconds:
            return None

        def levels(rows):
            return tuple((D(str(row.price)), D(str(row.amount))) for row in islice(rows, 32))

        book = BookSnapshot(observed, sequence, levels(native.bid_entries()), levels(native.ask_entries()))
        return book if book.valid() else None

    def _plan_hedge(self, exposure, book):
        venue = self.connectors[self._hedge]
        rule = venue.trading_rules[self._pair]
        # The cap applies even if the worst executable price reaches the slippage ceiling.
        worst = book.mid * (1 + self.config.hedge_slippage_bps / BPS)
        return plan_child(
            exposure, bids=book.bids, asks=book.asks, reference_price=book.mid,
            price_tick=rule.min_price_increment, qty_step=rule.min_base_amount_increment,
            min_qty=rule.min_order_size, min_notional=max(rule.min_notional_size, rule.min_order_value),
            max_child_qty=min(rule.max_order_size, self.config.max_order_notional / worst),
            slippage_bps=self.config.hedge_slippage_bps, fee_buffer_bps=self.config.hedge_fee_bps,
            available_base=venue.get_available_balance(self._base), available_quote=venue.get_available_balance(self._quote),
        )

    def _submit(self, role, side, quantity, price, now_ms):
        name = self._maker if role == "maker" else self._hedge
        venue = self.connectors[name]
        buy = side == "buy"
        kind = OrderType.LIMIT_MAKER if role == "maker" else OrderType.LIMIT
        trade = TradeType.BUY if buy else TradeType.SELL
        candidate = OrderCandidate(self._pair, role == "maker", kind, trade, quantity, price)
        if quantity * price > self.config.max_order_notional:
            return
        if venue.budget_checker.adjust_candidate(candidate, all_or_none=True).amount != quantity:
            return
        if venue.quantize_order_price(self._pair, price) != price or venue.quantize_order_amount(self._pair, quantity) != quantity:
            return
        cid = get_new_client_order_id(is_buy=buy, trading_pair=self._pair,
                                      hbot_order_id_prefix=venue.client_order_id_prefix, max_id_len=venue.client_order_id_max_length)
        # ExchangePyBase.buy/sell allocate IDs internally. Persist the identical
        # native client ID before scheduling their underlying order coroutine.
        if not self._journal.begin(cid, name, self._pair, role, side, quantity, price, now_ms):
            raise RuntimeError("client order ID collision")
        self._owned_ids.add(cid)
        self.start_tracking_limit_order(self._market_trading_pair_tuple(name, self._pair), cid, buy, price, quantity)
        oldest = min(self._observed[name][1] for name in (self._maker, self._hedge))
        age_budget = self.config.max_age_seconds - max(0, now_ms - oldest) / 1000
        deadline = self._last_clock_tick + age_budget
        task = safe_ensure_future(self._send_intent(venue, cid, role, side, trade, kind, quantity, price, deadline))
        self._submit_tasks.add(task)
        task.add_done_callback(self._submit_tasks.discard)

    def _dispatch_price_is_valid(self, role, side, quantity, price):
        # Feeds may reprice between reserving a client ID and running the connector coroutine.
        now_ms = int(self.current_timestamp * 1000)
        maker = self._book(self._maker, now_ms)
        hedge = self._book(self._hedge, now_ms)
        if maker is None or hedge is None:
            return False
        if role == "maker":
            target = self._maker_targets(maker, hedge, self._net, now_ms).get(side)
            if target is None:
                return False
            size, limit = target
            return quantity <= size and (price <= limit if side == "buy" else price >= limit)

        # The hedge is a marketable limit. Recompute the executable price for
        # exactly this reserved quantity, including depth, slippage and funding.
        exposure = -quantity if side == "buy" else quantity
        child = self._plan_hedge(exposure, hedge)
        return child is not None and child.quantity == quantity and child.limit_price == price

    async def _send_intent(self, venue, cid, role, side, trade, kind, quantity, price, deadline):
        # Another execution can arrive after we reserve the ID but before the
        # connector coroutine is dispatched. Reject an unsent obsolete intent locally.
        try:
            active = self._journal.active_orders(self._pair)
            blocked = (self._stopping or not self.config.enabled or self._fault or self._journal.halt_reason()
                       or (self._dir / "STOP_PG_LIVE").exists())
            if role == "hedge":
                # Recheck the target without counting this unsent child as live risk.
                other = [order for order in active if order.client_id != cid]
                _, requested = self._hedge_target(other, int(self.current_timestamp * 1000))
                allowed = cap_target(requested, self._hedgeable(self._net, active))
                blocked = blocked or self._unconfirmed_hedges or not self._reduces_exposure(side, quantity, allowed)
            else:
                _, requested = self._hedge_target(active, int(self.current_timestamp * 1000))
                reserved = sum((o.remaining for o in active if o.role == "maker" and o.side == side), D(0))
                blocked = (blocked or self._health.drain_requested or self._terminal_tasks or self._cancelled_at
                           or requested or self._unconfirmed_hedges or any(o.role == "hedge" for o in active)
                           or reserved > self._maker_capacity(side, self._net))
            if (blocked or time.monotonic() > deadline or not all(v.ready for v in self.connectors.values())
                    or self._audit is not None and not self._audit.allows()
                    or not self._dispatch_price_is_valid(role, side, quantity, price)):
                self._journal.abandon_unsent(cid)
                self.stop_tracking_limit_order(self._market_trading_pair_tuple(venue.name, self._pair), cid)
                self._owned_ids.discard(cid)
                return
            self._journal.claim_send(cid)
            await venue._create_order(trade_type=trade, order_id=cid, trading_pair=self._pair,
                                      amount=quantity, order_type=kind, price=price)
        except Exception as error:
            self._halt(f"ambiguous connector failure {venue.name} {cid}: {error}")

    def _maker_capacity(self, side, net):
        cfg = self.config
        venue = self.connectors[self._maker]
        limit = cfg.max_net_base
        if cfg.hedge_retention and abs(net) > cfg.hedge_dust_base:
            limit = cfg.hedge_retention.internal_limit
        return maker_capacity(side=side, net=net, net_limit=limit,
                              maker_deviation=venue.get_balance(self._base) - cfg.maker_target_base,
                              maker_limit=cfg.max_maker_deviation, fee_bps=cfg.maker_fee_bps,
                              lot_size=venue.trading_rules[self._pair].min_base_amount_increment)

    def _maker_targets(self, book, external, net, now_ms):
        cfg = self.config
        venue = self.connectors[self._maker]
        rule = venue.trading_rules[self._pair]
        model = replace(cfg.quote_model, tick_size=rule.min_price_increment, lot_size=rule.min_base_amount_increment,
                        min_quantity=rule.min_order_size, min_notional=max(rule.min_notional_size, rule.min_order_value),
                        target_inventory=cfg.maker_target_base, max_inventory=cfg.max_maker_deviation,
                        order_size=min(cfg.quote_amount, rule.max_order_size), levels=1, max_age_ms=1000 * cfg.max_age_seconds)
        targets = {}
        self._volatility.observe(book.timestamp_ms, book.mid)
        sigma = max(model.volatility, self._volatility.estimate() or D(0))
        for q in make_quotes(book, venue.get_balance(self._base), now_ms, model, volatility=sigma):
            buy = q.side == "buy"
            quantity = min(q.quantity, self._maker_capacity(q.side, net))
            if quantity <= 0 or quantity < model.min_quantity:
                continue
            offset = self._plan_hedge(quantity if buy else -quantity, external)
            if not offset or offset.quantity < quantity:
                continue
            # Bound economics at the hedge limit with both fee legs and minimum edge.
            edge, maker_fee, taker_fee = cfg.min_edge_bps/BPS, cfg.maker_fee_bps/BPS, cfg.hedge_fee_bps/BPS
            if buy:
                bound = offset.limit_price * (1 - taker_fee) / (1 + maker_fee + edge)
                price = (min(q.price, bound) / model.tick_size).to_integral_value(rounding=ROUND_FLOOR) * model.tick_size
            else:
                bound = offset.limit_price * (1 + taker_fee + edge) / (1 - maker_fee)
                price = (max(q.price, bound) / model.tick_size).to_integral_value(rounding=ROUND_CEILING) * model.tick_size
            if price > 0 and model.min_notional <= price * quantity <= cfg.max_order_notional:
                targets[q.side] = (quantity, price)
        return targets

    def _cancel(self, order, now_ms):
        if order.client_id in self._terminal_tasks:
            return  # The authenticated terminal check owns its own bounded receipt deadline.
        if order.client_id in self._cancelled_at:
            if now_ms - self._cancelled_at[order.client_id] < self.config.ack_timeout_seconds * 1000:
                return
            self._halt(f"cancel acknowledgement overdue: {order.client_id}")
            if not order.exchange_id:
                return
        if order.client_id in self.connectors[order.venue].in_flight_orders:
            self._cancelled_at[order.client_id] = now_ms
            if not order.exchange_id:
                self._pre_ack_cancel.add(order.client_id)
            self.connectors[order.venue].cancel(self._pair, order.client_id)

    async def _startup_check(self):
        try:
            await asyncio.wait_for(asyncio.gather(*(
                confirm_clear_open_orders(venue, self._pair) for venue in self.connectors.values()
            )), timeout=self.config.ack_timeout_seconds)
            if not all(venue.ready for venue in self.connectors.values()):
                raise ValueError("connector readiness changed during startup reconciliation")
            if self._stopping or self._audit is not None and not self._audit.allows():
                return
            if not self._journal.authorize_start(
                now_ms=time.time_ns() // 1_000_000, max_age_ms=self.config.resume_max_age_seconds * 1000
            ):
                raise ValueError("prior order history requires a verified statement and one-time resume authorization")
            self._startup_clear = True
        except Exception as error:
            self._halt(f"reconcile before startup: {error}")
        finally:
            if not self._startup_clear:
                self._startup_task = None

    def _hedge_target(self, active, now_ms):
        cfg = self.config
        age_ms = None if self._inherited_exposure or self._exposure_since is None else now_ms - self._exposure_since
        return hedge_target(net=self._net, orders=active, dust=cfg.hedge_dust_base,
                            hard_limit=cfg.max_net_base, age_ms=age_ms, draining=self._health.drain_requested,
                            retention=cfg.hedge_retention)

    def _observe_exposure(self, position, now_ms):
        if self._net is None and abs(position) > self.config.hedge_dust_base:
            self._inherited_exposure = True
        self._net = position
        if abs(position) <= self.config.hedge_dust_base:
            self._exposure_since = None
            self._inherited_exposure = False
        elif self._exposure_since is None:
            self._exposure_since = now_ms

    def _hedgeable(self, net, active):
        """Confirmed exposure that remains if every offsetting maker order fills.

        Orders awaiting cancellation still reserve their unfilled gross base.
        Allow for a base-denominated fee or rebate up to the configured buffers.
        """
        cfg = self.config
        if net is None or abs(net) <= cfg.hedge_dust_base:
            return D(0)
        reducing_side = "sell" if net > 0 else "buy"
        pending = sum((o.remaining for o in active if o.role == "maker" and o.side == reducing_side), D(0))
        residual = abs(net) - pending
        if residual <= cfg.hedge_dust_base:
            return D(0)
        # Both a base fee on a sale and a base rebate on a purchase can
        # increase its base impact. Never hedge more than the gross residual
        # or permit a fee-induced reversal larger than the allowed dust.
        fee_room = residual + cfg.hedge_dust_base - pending * cfg.maker_fee_bps / BPS
        capped = max(D(0), min(residual, fee_room / (1 + cfg.hedge_fee_bps / BPS)))
        return capped if net > 0 else -capped

    @staticmethod
    def _reduces_exposure(side, remaining, allowed):
        return (allowed > 0 and side == "sell" or allowed < 0 and side == "buy") and remaining <= abs(allowed)

    def _run(self, now_ms):
        cfg = self.config
        self._hedge_tier = None
        active = self._journal.active_orders(self._pair)
        if not cfg.enabled or self._stopping:
            return
        for venue in self.connectors.values():
            for cid, remote in venue.in_flight_orders.items():
                if remote.trading_pair == self._pair and self._journal.get_order(cid) is None:
                    self._halt(f"unresolved order on dedicated account: {venue.name} {cid}")
        if (self._dir / "STOP_PG_LIVE").exists():
            self._halt("operator stop file")
        if any(o.status == "pending" and now_ms - o.created_ms > cfg.ack_timeout_seconds*1000 for o in active):
            self._halt("order submission acknowledgement overdue")
        if self._exposure_since is not None and now_ms - self._exposure_since >= cfg.max_exposure_seconds * 1000:
            self._halt("unhedged inventory exceeded allowed execution time")
        halted = self._fault or self._journal.halt_reason()
        if halted or self._audit is not None and not self._audit.allows():
            if (not halted and self._audit.may_keep_working_orders and not self._health.drain_requested
                    and all(v.ready for v in self.connectors.values())
                    and all(self._book(name, now_ms) for name in (self._maker, self._hedge))):
                return
            for order in active:
                self._cancel(order, now_ms)
            return
        if any(not venue.ready for venue in self.connectors.values()):
            self._observed.clear()
            for order in active:
                self._cancel(order, now_ms)
            return
        maker, hedge = self._book(self._maker, now_ms), self._book(self._hedge, now_ms)
        if not self._startup_clear:
            if self._startup_task is None:
                self._startup_task = safe_ensure_future(self._startup_check())
            return
        self._fresh = {name for name, book in ((self._maker, maker), (self._hedge, hedge)) if book}
        if not maker or not hedge:
            for order in active:
                self._cancel(order, now_ms)
            return
        state = self._journal.snapshot(self._pair, maker.mid)
        self._observe_exposure(state.net_position, now_ms)
        if state.net_pnl <= -cfg.max_session_loss:
            self._halt("marked strategy loss limit reached")
            for order in active:
                self._cancel(order, now_ms)
            return
        children = [o for o in active if o.role == "hedge"]
        tier, requested = self._hedge_target(active, now_ms)
        self._hedge_tier = None if tier == "flat" else tier
        if children or requested or self._unconfirmed_hedges:
            allowed = self._hedgeable(state.net_position, active)
            for order in active:
                if (order.role == "maker" or not self._reduces_exposure(order.side, order.remaining, allowed)
                        or now_ms - order.created_ms >= cfg.hedge_timeout_seconds * 1000):
                    self._cancel(order, now_ms)
            target = cap_target(requested, allowed)
            if not children and not self._unconfirmed_hedges and target:
                child = self._plan_hedge(target, hedge)
                if child:
                    self._submit("hedge", child.side, child.quantity, child.limit_price, now_ms)
            return
        targets = {} if self._health.drain_requested else self._maker_targets(maker, hedge, state.net_position, now_ms)
        for order in active:
            proposal = targets.pop(order.side, None)
            expired = now_ms - order.created_ms >= cfg.quote_refresh_seconds * 1000
            # Worsened price bounds must be enforced immediately. Improvements
            # wait until refresh to preserve the existing price-time priority.
            if (proposal is None or order.remaining > proposal[0] or
                    (order.price > proposal[1] if order.side == "buy" else order.price < proposal[1]) or
                    (expired and order.price != proposal[1])):
                self._cancel(order, now_ms)
        if self._terminal_tasks or self._cancelled_at:
            return
        for side, (amount, price) in targets.items():
            self._submit("maker", side, amount, price, now_ms)

    def _publish(self):
        self._health.publish(
            enabled=self.config.enabled, maker_ready=self.connectors[self._maker].ready,
            hedge_ready=self.connectors[self._hedge].ready, maker_stale=self._maker not in self._fresh,
            hedge_stale=self._hedge not in self._fresh, pending_orders=len(self._journal.active_orders(self._pair)),
            net_exposure=self._net, halt_reason=self._fault or self._journal.halt_reason(),
            draining=self._health.drain_requested, hedge_tier=self._hedge_tier,
            account_audit=self._audit.state if self._audit else "disabled",
            audit_cutoff_ms=self._audit.cutoff_ms if self._audit else None,
            audit_valid_until_ms=self._audit.valid_until_ms if self._audit else None,
        )

    def tick(self, timestamp):
        if not self.ready_to_trade:
            self._publish()
        super().tick(timestamp)

    def on_tick(self):
        self._last_clock_tick = time.monotonic()
        self._decide()

    def _decide(self):
        self._fresh.clear()
        now_ms = int(self.current_timestamp * 1000)
        try:
            self._run(now_ms)
            self._publish()
        except Exception as error:
            self._halt(f"tick failure: {error}")
            # Keep working when the journal itself fails. Only touch orders
            # previously admitted by this worker or its persisted predecessor.
            for venue in self.connectors.values():
                for cid in self._owned_ids.intersection(venue.in_flight_orders):
                    if self.config.enabled and cid not in self._cancelled_at:
                        self._cancelled_at[cid] = now_ms
                        venue.cancel(self._pair, cid)

    def _event(self, event, handler):
        if self._closed:
            return
        try:
            order = self._journal.get_order(event.order_id)
            if order is not None:
                handler(event, order)
        except Exception as error:
            self._halt(f"reconcile {event.order_id}: {error}")

    def _accept_created(self, event, order):
        self._journal.accept(order.client_id, event.exchange_order_id)
        if order.client_id in self._pre_ack_cancel:
            # A withdrawal may have reached the venue before a delayed create.
            # Retry using the confirmed order identity and retain the reservation.
            self._pre_ack_cancel.discard(order.client_id)
            self._cancelled_at.pop(order.client_id, None)
            if order.status in ("pending", "open"):
                self._cancel(self._journal.get_order(order.client_id), int(self.current_timestamp * 1000))

    def did_create_buy_order(self, event):
        self._event(event, self._accept_created)

    did_create_sell_order = did_create_buy_order

    def did_cancel_order(self, event):
        self._event(event, self._schedule_cancel_check)

    def _schedule_cancel_check(self, event, order):
        if order.status == "cancelled" or order.client_id in self._terminal_tasks:
            return
        if order.role == "hedge":
            self._unconfirmed_hedges.add(order.client_id)
        task = safe_ensure_future(self._verify_cancel(order))
        self._terminal_tasks[order.client_id] = task

    async def _verify_cancel(self, order):
        try:
            async with asyncio.timeout(self.config.ack_timeout_seconds):
                cumulative = await confirmed_cancel_quantity(self.connectors[order.venue], order)
                arrived = asyncio.Event()
                self._fill_notifications[order.client_id] = arrived
                while True:
                    latest = self._journal.get_order(order.client_id)
                    if latest.filled_quantity > cumulative:
                        raise ValueError("journaled executions exceed authenticated terminal quantity")
                    if latest.filled_quantity == cumulative:
                        break
                    # Venue REST can lead the fill stream. Keep the intent and
                    # its reservation until actual fills arrive, or latch a timeout.
                    await arrived.wait()
                    arrived.clear()
                self._journal.finish(order.client_id, "filled" if cumulative == latest.quantity else "cancelled")
            self._cancelled_at.pop(order.client_id, None)
            self._owned_ids.discard(order.client_id)
            self._pre_ack_cancel.discard(order.client_id)
        except TimeoutError:
            self._halt(f"reconcile cancellation {order.client_id}: terminal proof or fill receipts timed out")
        except Exception as error:
            self._halt(f"reconcile cancellation {order.client_id}: {error}")
        finally:
            self._terminal_tasks.pop(order.client_id, None)
            self._fill_notifications.pop(order.client_id, None)
            self._unconfirmed_hedges.discard(order.client_id)

    did_expire_order = did_cancel_order

    def _confirm_completion(self, event, order):
        if event.base_asset != self._base or event.quote_asset != self._quote or event.base_asset_amount != order.quantity:
            raise ValueError("completion quantity or assets disagree with submitted order")
        if event.exchange_order_id is not None:
            self._journal.accept(order.client_id, str(event.exchange_order_id))
        self._journal.finish(order.client_id, "filled")

    def did_complete_buy_order(self, event):
        self._event(event, self._confirm_completion)
        self._cancelled_at.pop(event.order_id, None)
        self._pre_ack_cancel.discard(event.order_id)
        if not self._fault:
            self._owned_ids.discard(event.order_id)

    did_complete_sell_order = did_complete_buy_order

    def did_fail_order(self, event):
        self._event(event, lambda e, o: self._halt(f"ambiguous connector failure {o.venue} {o.client_id}"))

    def did_fill_order(self, event):
        self._event(event, self._book_fill)

    def _book_fill(self, event, order):
        if event.trading_pair != self._pair or event.trade_type not in (TradeType.BUY, TradeType.SELL):
            raise ValueError("unexpected fill pair or side")
        buy = event.trade_type == TradeType.BUY
        if ("buy" if buy else "sell") != order.side or not event.exchange_trade_id:
            raise ValueError("fill side mismatch or missing exchange trade identity")
        if event.exchange_order_id:
            exchange_id = str(event.exchange_order_id)
            if exchange_id != order.exchange_id:
                self._journal.accept(order.client_id, exchange_id)
        trade_id = str(event.exchange_trade_id)
        mid = self._journal.fill_mid(order.venue, self._pair, trade_id)
        if mid is None:
            # Both legs use the same maker-side benchmark for hedge basis attribution.
            book = self._book(self._maker, int(self.current_timestamp * 1000))
            if not book:
                raise ValueError("fresh maker benchmark missing for fill")
            mid = book.mid
        fees = {self._base: D(0), self._quote: D(0)}
        fee = event.trade_fee
        if fee.percent:
            if isinstance(fee, AddedToCostTradeFee):
                asset = self._quote if buy else self._base
            elif isinstance(fee, DeductedFromReturnsTradeFee):
                asset = self._base if buy else self._quote
            else:
                raise ValueError("unknown fee convention")
            asset = fee.percent_token or asset
            fees[asset] += fee.percent * (event.amount if asset == self._base else event.amount * event.price)
        for charge in fee.flat_fees:
            fees[charge.token] += charge.amount
        base_fee = fees[self._base]
        quantity = event.amount - base_fee if buy else event.amount + base_fee
        native_ms = native_execution_time_ms(self.connectors[order.venue], event, order)
        prior_ms = self._journal.fill_timestamp_ms(order.venue, self._pair, trade_id)
        if native_ms is None and self._audit is not None:
            native_ms = self._journal.native_execution_ms(order.venue, self._pair, trade_id)
            if native_ms is None:
                raise ValueError("independent audit requires an authoritative exchange execution time")
        receipt_ms = prior_ms if prior_ms is not None else native_ms
        if receipt_ms is None:
            receipt_ms = int(event.timestamp * 1000)
        receipt = Fill(order.venue, trade_id, self._pair, order.role, order.side, quantity.normalize(),
                       event.price.normalize(), mid.normalize(), (fees[self._quote] + base_fee*event.price).normalize(),
                       receipt_ms)
        if self._journal.record_fill(order.client_id, receipt, gross_quantity=event.amount, execution_time_ms=native_ms):
            if self._audit is not None:
                self._audit.observe_fill(native_ms)
            now_ms = int(self.current_timestamp * 1000)
            self._observe_exposure(self._journal.snapshot(self._pair, mid).net_position, now_ms)
            arrived = self._fill_notifications.get(order.client_id)
            if arrived:
                arrived.set()
            # The fill may have shrunk or flipped the hedge requirement while
            # a child was working. Request cancellation immediately on receipt.
            active = self._journal.active_orders(self._pair)
            allowed = self._hedgeable(self._net, active)
            for child in active:
                if child.role == "hedge" and not self._reduces_exposure(child.side, child.remaining, allowed):
                    self._cancel(child, now_ms)
            if order.status == "cancelled":
                self._halt(f"reconcile new execution after confirmed terminal cutoff: {order.client_id}")

    def format_status(self):
        reason = self._fault or self._journal.halt_reason()
        return (f"{super().format_status()}\nPG live enabled={self.config.enabled} "
                f"halt={reason or 'none'}\naudit={self._audit.state if self._audit else 'disabled'} "
                f"{self._audit.reason if self._audit else ''}\njournal={self._db_path}")

    async def on_stop(self):
        self._stopping = True
        if self._audit is not None:
            self._audit.stop()
        if self._audit_wakeup is not None:
            self._audit_wakeup.cancel()
            self._audit_wakeup = None
        try:
            if self.config.enabled:
                for order in self._journal.active_orders(self._pair):
                    self._cancel(order, int(self.current_timestamp * 1000))
            if self._submit_tasks:
                _, pending = await asyncio.wait(tuple(self._submit_tasks), timeout=self.config.ack_timeout_seconds)
                if pending:
                    self._halt("ambiguous connector failure during shutdown; reconcile claimed intents")
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            if self.config.enabled:
                for order in self._journal.active_orders(self._pair):
                    self._cancel(order, int(self.current_timestamp * 1000))
            await super().on_stop()
        finally:
            if self._startup_task is not None:
                self._startup_task.cancel()
                await asyncio.gather(self._startup_task, return_exceptions=True)
            while self._terminal_tasks:
                await asyncio.gather(*tuple(self._terminal_tasks.values()), return_exceptions=True)
            self._closed = True
            try:
                if self._audit is not None:
                    await self._audit.close()
                self._health.close()
            finally:
                self._journal.close()
