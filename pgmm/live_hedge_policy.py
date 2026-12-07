"""Optional retention policy for confirmed live inventory, in signed base units."""

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, localcontext

from .hedge import Exposure

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class LiveHedgeRetention:
    internal_limit: Decimal
    partial_ratio: Decimal
    max_wait_ms: int

    def __post_init__(self):
        if not isinstance(self.internal_limit, Decimal) or not self.internal_limit.is_finite() or self.internal_limit < 0:
            raise ValueError("internal_limit must be a nonnegative finite base quantity")
        if not isinstance(self.partial_ratio, Decimal) or not self.partial_ratio.is_finite() or not ZERO < self.partial_ratio <= ONE:
            raise ValueError("partial_ratio must be in (0, 1]")
        if type(self.max_wait_ms) is not int or self.max_wait_ms <= 0:
            raise ValueError("max_wait_ms must be a positive integer")

    def validate_limits(self, *, dust: Decimal, hard_limit: Decimal, hard_timeout_ms: int):
        if not dust <= self.internal_limit < hard_limit or self.max_wait_ms >= hard_timeout_ms:
            raise ValueError("retention requires dust <= internal_limit < max_net_base and a wait below the hard timeout")


def hedge_target(*, net, orders, dust, hard_limit, age_ms, draining, retention):
    """Choose a tier and signed target before applying execution reservations.

    A working order may move the tier up, but only booked net inventory can
    become a hedge. Pass the age of the continuous above-dust exposure episode;
    an unknown age (e.g. inherited inventory at restart) bypasses retention.
    """
    if not isinstance(net, Decimal) or not net.is_finite() or (age_ms is not None and age_ms < 0):
        raise ValueError("invalid position or exposure clock")
    if abs(net) <= dust:
        return "flat", ZERO
    if retention is None:
        return "immediate", net
    if draining or age_ms is None or age_ms >= retention.max_wait_ms:
        return "urgent", net
    remaining = {("maker", "buy"): ZERO, ("maker", "sell"): ZERO,
                 ("hedge", "buy"): ZERO, ("hedge", "sell"): ZERO}
    for order in orders:
        remaining[order.role, order.side] += order.remaining
    exposure = Exposure(net, ZERO, remaining["maker", "buy"], remaining["maker", "sell"],
                        remaining["hedge", "buy"], remaining["hedge", "sell"])
    peak = max(abs(bound) for bound in exposure.bounds)
    if peak >= hard_limit:
        return "urgent", net
    if peak > retention.internal_limit:
        return "partial", net * retention.partial_ratio
    return "internal", ZERO


def cap_target(target, allowed):
    """Intersect the policy target with fee-adjusted cancel/fill reservations."""
    if target * allowed <= 0:
        return ZERO
    return min(abs(target), abs(allowed)).copy_sign(target)


def maker_capacity(*, side, net, net_limit, maker_deviation, maker_limit, fee_bps, lot_size):
    """Maximum total gross maker size on one side, including its open orders.

    A sell charged in base and a buy rebated in base can change inventory by
    more than the matched size. The buffer applies to each gross lot.
    """
    if side not in ("buy", "sell"):
        raise ValueError("unknown maker side")
    if not all(isinstance(v, Decimal) and v.is_finite()
               for v in (net, net_limit, maker_deviation, maker_limit, fee_bps, lot_size)):
        raise ValueError("invalid maker capacity input")
    if min(net_limit, maker_limit, fee_bps) < ZERO or lot_size <= ZERO:
        raise ValueError("invalid maker limits or lot")
    with localcontext() as ctx:
        ctx.prec = 96
        ctx.rounding = ROUND_FLOOR
        sign = ONE if side == "buy" else -ONE
        room = min(net_limit - sign * net, maker_limit - sign * maker_deviation)
        base_per_lot = lot_size * (ONE + fee_bps / 10000)
        lots = (max(ZERO, room) / base_per_lot).to_integral_value()
        return lots * lot_size
