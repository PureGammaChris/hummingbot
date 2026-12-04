"""Deterministic, single-base-asset exposure and external hedge routing.

Positions are signed base units relative to the inventory target. Depth and
capacity are executable base units at the quoted limit for a single snapshot.
Routes are IOC intents. Callers reserve accepted intents until reconciled.
"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Sequence

D = Decimal
ZERO = D("0")
ONE = D("1")
BPS = D("10000")


def _finite(*values: Decimal) -> None:
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in values):
        raise ValueError("expected finite Decimal inputs")


def _nonnegative(*values: Decimal) -> None:
    _finite(*values)
    if any(v < ZERO for v in values):
        raise ValueError("expected nonnegative inputs")


@dataclass(frozen=True)
class Exposure:
    maker_position: Decimal
    hedge_position: Decimal = ZERO
    open_maker_buys: Decimal = ZERO
    open_maker_sells: Decimal = ZERO
    pending_hedge_buys: Decimal = ZERO
    pending_hedge_sells: Decimal = ZERO

    def __post_init__(self) -> None:
        _finite(self.maker_position, self.hedge_position)
        _nonnegative(
            self.open_maker_buys, self.open_maker_sells,
            self.pending_hedge_buys, self.pending_hedge_sells,
        )

    @property
    def net(self) -> Decimal:
        return self.maker_position + self.hedge_position

    @property
    def committed(self) -> Decimal:
        return self.net + self.pending_hedge_buys - self.pending_hedge_sells

    @property
    def bounds(self) -> tuple[Decimal, Decimal]:
        # Opposite sides need not fill together.
        return (
            self.net - self.open_maker_sells - self.pending_hedge_sells,
            self.net + self.open_maker_buys + self.pending_hedge_buys,
        )


@dataclass(frozen=True)
class FlowProfile:
    """One customer/cohort's observed flow during the trailing policy window."""

    customer_buy_qty: Decimal = ZERO
    customer_sell_qty: Decimal = ZERO
    trade_count: int = 0

    def __post_init__(self) -> None:
        _nonnegative(self.customer_buy_qty, self.customer_sell_qty)
        if self.trade_count < 0:
            raise ValueError("trade_count must be nonnegative")

    def adds_risk(self, net: Decimal, policy: "HedgePolicy") -> bool:
        total = self.customer_buy_qty + self.customer_sell_qty
        signed = self.customer_buy_qty - self.customer_sell_qty
        # Customer buys leave the local market maker shorter.
        return (
            total > ZERO and signed * net < ZERO
            and total >= policy.flow_volume_threshold
            and self.trade_count >= policy.flow_trade_threshold
            and abs(signed) / total >= policy.flow_concentration
        )


@dataclass(frozen=True)
class HedgePolicy:
    internal_limit: Decimal = D("1")
    hard_limit: Decimal = D("3")
    partial_ratio: Decimal = D("0.5")
    max_wait_ms: int = 30_000
    max_book_age_ms: int = 2_000
    flow_volume_threshold: Decimal = D("1")
    flow_trade_threshold: int = 3
    flow_concentration: Decimal = D("0.75")

    def __post_init__(self) -> None:
        _nonnegative(
            self.internal_limit, self.hard_limit, self.partial_ratio,
            self.flow_volume_threshold, self.flow_concentration,
        )
        if self.hard_limit <= self.internal_limit:
            raise ValueError("hard_limit must exceed internal_limit")
        if not ZERO < self.partial_ratio <= ONE or self.flow_concentration > ONE:
            raise ValueError("invalid hedge ratio or concentration")
        if min(self.max_wait_ms, self.max_book_age_ms, self.flow_trade_threshold) < 0:
            raise ValueError("time and count thresholds must be nonnegative")


@dataclass(frozen=True)
class HedgeVenue:
    name: str
    bid: Decimal
    ask: Decimal
    bid_depth: Decimal
    ask_depth: Decimal
    timestamp_ms: int
    fee_bps: Decimal = ZERO
    impact_bps: Decimal = ZERO
    qty_step: Decimal = D("0.00000001")
    min_notional: Decimal = ZERO
    # Adapter converts collateral/margin availability to side-specific units.
    buy_capacity: Decimal | None = None
    sell_capacity: Decimal | None = None
    available: bool = True

    def __post_init__(self) -> None:
        _finite(self.bid, self.ask, self.fee_bps)
        _nonnegative(
            self.bid_depth, self.ask_depth, self.impact_bps,
            self.qty_step, self.min_notional,
        )
        for capacity in (self.buy_capacity, self.sell_capacity):
            if capacity is not None:
                _nonnegative(capacity)
        if not self.name or self.bid <= ZERO or self.ask < self.bid:
            raise ValueError("invalid venue name or book")
        if self.qty_step == ZERO or self.timestamp_ms < 0:
            raise ValueError("invalid order step or timestamp")
        if not -BPS < self.fee_bps + self.impact_bps < BPS:
            raise ValueError("invalid proportional cost")


@dataclass(frozen=True)
class HedgeOrder:
    venue: str
    side: str
    qty: Decimal
    limit_price: Decimal
    expected_unit_price: Decimal  # Effective price after fee and estimated impact.


@dataclass(frozen=True)
class HedgePlan:
    tier: str
    orders: tuple[HedgeOrder, ...]
    residual: Decimal  # Assuming all pending hedges and all proposed orders fill.
    unallocated: Decimal  # Target quantity unfilled by the selected venues.
    reason: str


def plan_hedge(
    exposure: Exposure, venues: Sequence[HedgeVenue],
    policy: HedgePolicy = HedgePolicy(), flow: FlowProfile = FlowProfile(),
    *, now_ms: int, exposure_since_ms: int,
) -> HedgePlan:
    """Plan a deterministic routing cycle. Times use the same millisecond clock.

    exposure_since_ms is the start of the current continuous same-sign exposure.
    Reset it when inventory crosses zero. Age limits also apply to small positions.
    """
    if not 0 <= exposure_since_ms <= now_ms:
        raise ValueError("invalid exposure observation time")
    if len({v.name for v in venues}) != len(venues):
        raise ValueError("duplicate venue snapshot")
    committed = exposure.committed
    peak = max(abs(bound) for bound in exposure.bounds)
    timed_out = now_ms - exposure_since_ms >= policy.max_wait_ms
    if peak >= policy.hard_limit or (timed_out and committed):
        tier, ratio = "urgent", ONE
    elif peak > policy.internal_limit or flow.adds_risk(exposure.net, policy):
        tier, ratio = "partial", policy.partial_ratio
    else:
        tier, ratio = "internal", ZERO

    # Apply ratio to the filled position. Subtract acknowledged in-flight orders
    # from the target, so a replay cannot schedule a second partial hedge.
    target = abs(exposure.net) * ratio
    if exposure.net < ZERO:
        side = "buy"
        pending, opposite = exposure.pending_hedge_buys, exposure.pending_hedge_sells
    else:
        side = "sell"
        pending, opposite = exposure.pending_hedge_sells, exposure.pending_hedge_buys
    if opposite or pending > abs(exposure.net):
        return HedgePlan(tier, (), committed, ZERO, "reconcile_pending")
    if tier == "internal":
        return HedgePlan(tier, (), committed, ZERO, "inside_budget")
    remaining = max(ZERO, target - pending)
    if remaining == ZERO:
        return HedgePlan(tier, (), committed, ZERO, "no_additional_hedge")

    candidates = []
    for venue in venues:
        if not venue.available or not 0 <= now_ms - venue.timestamp_ms <= policy.max_book_age_ms:
            continue
        rate = (venue.fee_bps + venue.impact_bps) / BPS
        if side == "buy":
            price, depth, cap = venue.ask, venue.ask_depth, venue.buy_capacity
            effective = price * (ONE + rate)
            rank = effective
        else:
            price, depth, cap = venue.bid, venue.bid_depth, venue.sell_capacity
            effective = price * (ONE - rate)
            rank = -effective
        executable_depth = min(depth, cap) if cap is not None else depth
        candidates.append((rank, venue.name, venue, price, executable_depth, effective))

    orders = []
    for _, name, venue, price, depth, effective in sorted(candidates):
        lots = (min(remaining, depth) / venue.qty_step).to_integral_value(rounding=ROUND_DOWN)
        qty = lots * venue.qty_step
        if qty > ZERO and qty * price >= venue.min_notional:
            orders.append(HedgeOrder(name, side, qty, price, effective))
            remaining -= qty
            committed += qty if side == "buy" else -qty
        if remaining == ZERO:
            break
    reason = "insufficient_executable_depth" if remaining else "routed"
    return HedgePlan(tier, tuple(orders), committed, remaining, reason)
