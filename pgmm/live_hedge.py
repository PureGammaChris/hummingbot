"""Size one marketable spot LIMIT hedge against a fresh external depth snapshot."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10000)
Levels = Iterable[tuple[Decimal, Decimal]]


@dataclass(frozen=True)
class HedgeChild:
    side: str
    quantity: Decimal
    limit_price: Decimal
    expected_vwap: Decimal


def _finite(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _snap(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    return (value / step).to_integral_value(rounding=rounding) * step


def _valid_levels(levels: tuple, *, bids: bool) -> bool:
    previous = None
    for price, amount in levels:
        if not all(_finite(value) and value > ZERO for value in (price, amount)):
            return False
        if previous is not None and (price >= previous if bids else price <= previous):
            return False
        previous = price
    return bool(levels)


def plan_child(
    net_exposure: Decimal,
    *,
    bids: Levels,
    asks: Levels,
    reference_price: Decimal,
    price_tick: Decimal,
    qty_step: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
    max_child_qty: Decimal,
    slippage_bps: Decimal,
    fee_buffer_bps: Decimal,
    available_base: Decimal,
    available_quote: Decimal,
) -> HedgeChild | None:
    """Select the largest affordable child, using the tightest limit for a tie.

    net_exposure is the signed base delta still requiring execution after
    confirmed fills and working child reservations. Positive exposure sells.
    Slippage bounds the submitted price relative to reference_price. The fee
    buffer reserves extra funds in the spending asset. The adapter must ensure
    fresh snapshots, correct trading-rule increments, and terminal-state or
    exchange reconciliation of earlier hedge attempts before resubmission.
    """
    if not all(_finite(x) and x > ZERO for x in (price_tick, qty_step, max_child_qty)):
        raise ValueError("tick, step and child cap must be positive finite decimals")
    if not all(_finite(x) and ZERO <= x < BPS for x in (slippage_bps, fee_buffer_bps)):
        raise ValueError("slippage and fee buffers must be in [0, 10000) bps")
    if not all(_finite(x) and x >= ZERO for x in (min_qty, min_notional)):
        raise ValueError("venue minimums must be nonnegative finite decimals")
    if not all(_finite(x) and x >= ZERO for x in (available_base, available_quote)):
        return None
    if not _finite(net_exposure) or not net_exposure or not _finite(reference_price) or reference_price <= ZERO:
        return None
    bids, asks = tuple(bids), tuple(asks)
    if not _valid_levels(bids, bids=True) or not _valid_levels(asks, bids=False) or bids[0][0] >= asks[0][0]:
        return None

    buy = net_exposure < ZERO
    levels = asks if buy else bids
    price_bound = reference_price * (ONE + slippage_bps / BPS if buy else ONE - slippage_bps / BPS)
    fee_factor = ONE + fee_buffer_bps / BPS
    cap = min(abs(net_exposure), max_child_qty)
    if not buy:
        cap = min(cap, available_base / fee_factor)

    best_qty, best_price, depth = ZERO, ZERO, ZERO
    for price, amount in levels:
        limit = _snap(price, price_tick, ROUND_CEILING if buy else ROUND_FLOOR)
        if limit <= ZERO or (limit > price_bound if buy else limit < price_bound):
            break
        depth += amount
        affordable = min(cap, available_quote / (limit * fee_factor)) if buy else cap
        qty = _snap(min(depth, affordable), qty_step, ROUND_FLOOR)
        if qty >= min_qty and qty * limit >= min_notional and qty > best_qty:
            best_qty, best_price = qty, limit
        if best_qty >= cap:
            break
    if not best_qty:
        return None

    remaining, gross = best_qty, ZERO
    for price, amount in levels:
        fill = min(remaining, amount)
        gross += fill * price
        remaining -= fill
        if not remaining:
            break
    return HedgeChild("buy" if buy else "sell", best_qty, best_price, gross / best_qty)
