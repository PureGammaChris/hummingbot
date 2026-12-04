"""Event-time paper engine. A run starts flat and owns a fresh state directory."""

from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, localcontext
from pathlib import Path

from .hedge import Exposure, FlowProfile, HedgePolicy, HedgeVenue, plan_hedge
from .ledger import Fill, Ledger
from .limits import FlowWindow, gate_quotes
from .oms import PaperOMS
from .performance import summarize
from .receipts import ReceiptJournal
from .quotes import BookSnapshot, OrderBook, QuoteConfig, make_quotes
from .volatility import RollingVolatility

D = Decimal
ZERO = D(0)


@dataclass(frozen=True)
class ReplayConfig:
    symbol: str = "BASE-QUOTE"
    allocated_capital: Decimal = D("1000")
    loss_limit: Decimal = D("10")
    maker_fee_bps: Decimal = D("1")
    quotes: QuoteConfig = QuoteConfig()
    hedge: HedgePolicy = HedgePolicy(internal_limit=D("0.25"), hard_limit=D("0.48"),
                                    max_wait_ms=2500, flow_volume_threshold=D("0.10"),
                                    flow_trade_threshold=2)
    volatility_window_ms: int = 0
    quote_interval_ms: int = 250
    hedge_interval_ms: int = 250
    flow_window_ms: int = 5000

    def __post_init__(self):
        if self.volatility_window_ms < 0:
            raise ValueError("volatility window cannot be negative")
        for n in (self.allocated_capital, self.loss_limit):
            if not n.is_finite() or n <= 0:
                raise ValueError("capital and loss limit must be finite and positive")
        if min(self.quote_interval_ms, self.hedge_interval_ms, self.flow_window_ms) <= 0:
            raise ValueError("cadences must be positive")


class Session:
    def __init__(self, config, oms, ledger, receipts):
        self.receipts = receipts
        self.volatility = None
        self.cfg = config
        self.oms = oms
        self.ledger = ledger
        self.book = OrderBook()
        self.venues = {}
        self.flow = FlowWindow(config.flow_window_ms)
        self.last_mid = None
        self.net = ZERO
        self.since = 0
        self.next_quote = 0
        self.next_hedge = 0
        self.halted = False
        self.turnover = ZERO
        self.counts = Counter()
        self.tiers = Counter()
        self.pnl = []

    def book_fill(self, fill):
        if self.ledger.record_fill(fill):
            self.turnover += fill.price * fill.quantity
            self.counts[fill.role + "_fills"] += 1

    def sigma(self):
        estimate = self.volatility.estimate() if self.volatility else None
        return self.cfg.quotes.volatility if estimate is None else estimate

    def quote(self, book, snap, now):
        quotes = make_quotes(book, snap.maker_position, now, self.cfg.quotes, volatility=self.sigma())
        quotes = gate_quotes(quotes, snap.net_position, self.cfg.hedge.hard_limit,
                             snap.net_pnl, self.cfg.loss_limit)
        depth = {(side, price): qty for side, levels in (("buy", book.bids), ("sell", book.asks))
                 for price, qty in levels}
        self.oms.sync_quotes(quotes, now, depth=depth)
        self.next_quote = now + self.cfg.quote_interval_ms

    def would_cross(self, book):
        return any(order.price >= book.asks[0][0] if order.side == "buy" else
                   order.price <= book.bids[0][0] for order in self.oms.active_orders())

    def hedge(self, snap, now, event_index):
        orders = self.oms.active_orders()
        buys = sum((o.remaining for o in orders if o.side == "buy"), ZERO)
        sells = sum((o.remaining for o in orders if o.side == "sell"), ZERO)
        exposure = Exposure(snap.maker_position, snap.hedge_position, buys, sells)
        args = dict(now_ms=now, exposure_since_ms=self.since)
        policy = self.cfg.hedge
        flow = next((profile for profile in self.flow.profiles(now)
                     if profile.adds_risk(exposure.net, policy)), FlowProfile())
        plan = plan_hedge(exposure, list(self.venues.values()), policy, flow, **args)
        if plan.tier != "urgent" and now < self.next_hedge:
            return None
        self.next_hedge = now + self.cfg.hedge_interval_ms
        self.tiers[plan.tier] += 1
        for order in plan.orders:
            venue = self.venues[order.venue]
            buy = order.side == "buy"
            fee = order.qty * order.limit_price * venue.fee_bps / 10000
            receipt = Fill(order.venue, f"ioc/{event_index}", self.cfg.symbol, "hedge",
                           order.side, order.qty, order.limit_price, self.last_mid, fee, now)
            self.receipts.record(receipt)
            self.book_fill(receipt)
            depth_key = "ask_depth" if buy else "bid_depth"
            cap_key = "buy_capacity" if buy else "sell_capacity"
            remaining = {depth_key: getattr(venue, depth_key) - order.qty}
            if getattr(venue, cap_key) is not None:
                remaining[cap_key] = getattr(venue, cap_key) - order.qty
            self.venues[order.venue] = replace(venue, **remaining)
        return plan

    def step(self, index, event):
        now, kind = event["ts"], event["type"]
        previous_book = self.book.snapshot
        if kind == "book":
            self.book.reset(BookSnapshot(now, event["seq"], event["bids"], event["asks"]))
        elif kind == "delta":
            self.book.update(now, event["seq"], event["bids"], event["asks"])
        elif kind == "venue":
            params = {key: value for key, value in event.items() if key not in ("ts", "type")}
            self.venues[event["name"]] = HedgeVenue(timestamp_ms=now, **params)
        book = self.book.snapshot
        fresh = book is not None and now - book.timestamp_ms <= self.cfg.quotes.max_age_ms
        if not fresh:
            self.volatility = None
            self.next_quote = 0
            self.oms.sync_quotes([], now)
            self.counts["unavailable_book_events"] += 1
        elif book:
            self.last_mid = book.mid
            if self.cfg.volatility_window_ms and book is not previous_book:
                if self.volatility is None or previous_book is None or now - previous_book.timestamp_ms > self.cfg.quotes.max_age_ms:
                    self.volatility = RollingVolatility(self.cfg.volatility_window_ms)
                self.volatility.observe(now, self.last_mid)
        if self.last_mid is None:
            return {"ts": now, "type": kind, "book_fresh": False}
        fills = []
        if kind == "trade" and fresh:
            fills = self.oms.process_trade(event["id"], event["side"], event["price"], event["qty"], now)
            for fill in fills:
                fee = fill.price * fill.quantity * self.cfg.maker_fee_bps / 10000
                self.book_fill(Fill("paper-maker", fill.fill_id, self.cfg.symbol, "maker", fill.side,
                                    fill.quantity, fill.price, self.last_mid, fee, now))
            if fills:
                self.flow.observe(event["cohort"], event["side"], sum(f.quantity for f in fills), now)
        snap = self.ledger.snapshot(self.cfg.symbol, self.last_mid)
        if self.net * snap.net_position <= 0 and snap.net_position != self.net:
            self.since = now
        self.halted |= snap.net_pnl <= -self.cfg.loss_limit
        if self.halted:
            self.oms.sync_quotes([], now)
        elif fresh and (now >= self.next_quote or fills or self.would_cross(book)):
            self.quote(book, snap, now)
        plan = self.hedge(snap, now, index)
        final = self.ledger.snapshot(self.cfg.symbol, self.last_mid)
        if final.net_pnl <= -self.cfg.loss_limit:
            self.halted = True
            self.oms.sync_quotes([], now)
        elif fresh and plan and plan.orders and not self.halted:
            self.quote(book, final, now)
        self.net = final.net_position
        self.pnl.append(final.net_pnl)
        venues = {
            name: {"age_ms": now - venue.timestamp_ms, "available": venue.available,
                   "mid_basis_bps": ((venue.ask + venue.bid) / (2 * self.last_mid) - 1) * 10000,
                   "buy_capacity": venue.buy_capacity, "sell_capacity": venue.sell_capacity}
            for name, venue in self.venues.items()
        }
        return {"ts": now, "type": kind, "book_fresh": fresh, "halted": self.halted,
                "mark": self.last_mid, "volatility": self.sigma(), "venues": venues,
                "open_orders": len(self.oms.active_orders()), "net_position": self.net,
                "net_pnl": final.net_pnl, "hedge_decision": asdict(plan) if plan else None}


def replay(events, directory: Path, config: ReplayConfig, emit):
    if not events:
        raise ValueError("empty replay tape")
    if any((directory / name).exists() for name in ("orders.sqlite", "ledger.sqlite", "hedge-receipts.sqlite")):
        raise FileExistsError("use a fresh directory for each replay")
    # Exclusive creation also prevents concurrent callers sharing a fresh directory.
    (directory / ".session").touch(exist_ok=False)
    with (
        closing(PaperOMS(directory / "orders.sqlite")) as oms,
        Ledger(directory / "ledger.sqlite") as ledger,
        closing(ReceiptJournal(directory)) as receipts,
        localcontext() as decimals,
    ):
        decimals.prec = 96
        session = Session(config, oms, ledger, receipts)
        for i, event in enumerate(events):
            emit(session.step(i, event))
        if session.last_mid is None:
            raise ValueError("no valid maker book in tape")
        now = events[-1]["ts"]
        oms.sync_quotes([], now)
        check = receipts.check(oms, ledger, config.symbol, session.last_mid, config.maker_fee_bps)
        if not check.ok:
            raise RuntimeError("paper fill reconciliation failed")
        return {"mode": "paper", "events": len(events), "counts": dict(session.counts),
                "tiers": dict(session.tiers), "loss_halt": session.halted,
                "open_orders_at_shutdown": len(oms.active_orders()),
                "snapshot": asdict(ledger.snapshot(config.symbol, session.last_mid)),
                "performance": asdict(summarize(session.pnl, session.turnover, config.allocated_capital,
                                                duration_ms=now - events[0]["ts"])),
                "reconciliation": asdict(check)}
