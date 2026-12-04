"""Sequence-checked order books and deterministic spot maker targets."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal

D = Decimal
Levels = tuple[tuple[Decimal, Decimal], ...]


def _valid_decimal(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


@dataclass(frozen=True)
class BookSnapshot:
    timestamp_ms: int
    sequence: int
    bids: Levels
    asks: Levels

    @property
    def mid(self) -> Decimal:
        return (self.bids[0][0] + self.asks[0][0]) / 2

    def valid(self) -> bool:
        if type(self.sequence) is not int or self.sequence < 0:
            return False
        if type(self.timestamp_ms) is not int or self.timestamp_ms < 0:
            return False
        for levels, descending in ((self.bids, True), (self.asks, False)):
            if not levels:
                return False
            previous = None
            for price, size in levels:
                if not all(_valid_decimal(x) and x > 0 for x in (price, size)):
                    return False
                if previous is not None:
                    if descending and price >= previous:
                        return False
                    if not descending and price <= previous:
                        return False
                previous = price
        return self.bids[0][0] < self.asks[0][0]


class OrderBook:
    """Full snapshots plus contiguous, absolute-size price-level updates.

    The venue adapter must normalize its cursor protocol to contiguous sequence
    numbers. A missing update invalidates the book until a fresh snapshot.
    """

    def __init__(self) -> None:
        self.snapshot: BookSnapshot | None = None
        self._watermark = -1

    def reset(self, snapshot: BookSnapshot) -> bool:
        if snapshot.sequence < self._watermark:
            return False
        self._watermark = snapshot.sequence
        self.snapshot = snapshot if snapshot.valid() else None
        return self.snapshot is not None

    def update(self, timestamp_ms: int, sequence: int, bids: Levels, asks: Levels) -> bool:
        current = self.snapshot
        if sequence <= self._watermark:
            return False
        self._watermark = sequence
        self.snapshot = None
        if current is None or sequence != current.sequence + 1 or timestamp_ms < current.timestamp_ms:
            return False

        updated = []
        for original, changes, descending in ((current.bids, bids, True), (current.asks, asks, False)):
            levels = dict(original)
            for price, size in changes:
                if not _valid_decimal(price) or price <= 0 or not _valid_decimal(size) or size < 0:
                    return False
                if size == 0:
                    levels.pop(price, None)
                else:
                    levels[price] = size
            updated.append(tuple(sorted(levels.items(), reverse=descending)))
        return self.reset(BookSnapshot(timestamp_ms, sequence, updated[0], updated[1]))


@dataclass(frozen=True)
class QuoteConfig:
    """AS parameters use absolute price units, base inventory, and seconds.

    volatility is the standard deviation of price change per square-root second.
    kappa is the exponential arrival-rate decay per unit of price distance.
    Fee and spacing inputs are in basis points. max_inventory bounds the signed
    deviation from target_inventory across all levels on either side.
    """

    gamma: Decimal = D("0.05")
    volatility: Decimal = D("0.1")
    horizon_seconds: Decimal = D("30")
    kappa: Decimal = D("8")
    target_inventory: Decimal = D("0")
    max_inventory: Decimal = D("5")
    tick_size: Decimal = D("0.01")
    lot_size: Decimal = D("0.001")
    min_quantity: Decimal = D("0.001")
    min_notional: Decimal = D("1")
    order_size: Decimal = D("0.1")
    levels: int = 2
    level_spacing_bps: Decimal = D("3")
    cost_floor_bps: Decimal = D("1")
    imbalance_weight: Decimal = D("0.25")
    depth_fraction: Decimal = D("1")
    max_age_ms: int = 2000

    def __post_init__(self) -> None:
        positive = (self.gamma, self.horizon_seconds, self.kappa, self.max_inventory,
                    self.tick_size, self.lot_size, self.order_size)
        nonnegative = (self.volatility, self.min_quantity, self.min_notional,
                       self.level_spacing_bps, self.cost_floor_bps)
        if not all(_valid_decimal(x) and x > 0 for x in positive):
            raise ValueError("expected positive finite model parameters and order increments")
        if not all(_valid_decimal(x) and x >= 0 for x in nonnegative):
            raise ValueError("expected finite, nonnegative floors, spacing and volatility")
        if not _valid_decimal(self.target_inventory):
            raise ValueError("target inventory must be finite")
        if not all(_valid_decimal(x) and 0 <= x <= 1 for x in (self.imbalance_weight, self.depth_fraction)):
            raise ValueError("imbalance weight and depth fraction must be in [0, 1]")
        if type(self.levels) is not int or self.levels < 1:
            raise ValueError("levels must be a positive integer")
        if type(self.max_age_ms) is not int or self.max_age_ms < 0:
            raise ValueError("max_age_ms must be a nonnegative integer")


@dataclass(frozen=True)
class Quote:
    side: Literal["buy", "sell"]
    price: Decimal
    quantity: Decimal
    level: int


def _snap(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    return (value / step).to_integral_value(rounding=rounding) * step


def make_quotes(book: BookSnapshot, inventory: Decimal, now_ms: int,
                config: QuoteConfig = QuoteConfig(), *, volatility: Decimal | None = None) -> list[Quote]:
    """Produce the complete desired ladder, with level zero closest to market.

    Inventory includes filled positions. A caller must reconcile the target
    with outstanding orders before adding quantity. An empty ladder requests
    cancellation of all existing quotes.
    """
    sigma = config.volatility if volatility is None else volatility
    if not (_valid_decimal(inventory) and _valid_decimal(sigma) and sigma >= 0):
        return []
    if not book.valid() or not 0 <= now_ms - book.timestamp_ms <= config.max_age_ms:
        return []

    bid, bid_size = book.bids[0]
    ask, ask_size = book.asks[0]
    mid = book.mid
    microprice = (ask * bid_size + bid * ask_size) / (bid_size + ask_size)
    deviation = inventory - config.target_inventory
    risk = config.gamma * sigma ** 2 * config.horizon_seconds
    center = mid + config.imbalance_weight * (microprice - mid) - deviation * risk
    liquidity_term = (1 + config.gamma / config.kappa).ln() / config.gamma
    half_spread = max(risk / 2 + liquidity_term, mid * config.cost_floor_bps / 10000)
    spacing = max(config.tick_size, mid * config.level_spacing_bps / 10000)

    # Guard against crossing the opposite best quote after an inventory shift.
    top_buy = min(center - half_spread, ask - config.tick_size)
    top_sell = max(center + half_spread, bid + config.tick_size)
    targets = []
    for side, top, available, depth in (
        ("buy", top_buy, config.max_inventory - deviation, bid_size),
        ("sell", top_sell, config.max_inventory + deviation, ask_size),
    ):
        remaining = min(available, depth * config.depth_fraction)
        for level in range(config.levels):
            if side == "buy":
                price = _snap(top - level * spacing, config.tick_size, ROUND_FLOOR)
            else:
                price = _snap(top + level * spacing, config.tick_size, ROUND_CEILING)
            quantity = _snap(min(config.order_size, remaining), config.lot_size, ROUND_FLOOR)
            if quantity <= 0 or quantity < config.min_quantity:
                break
            if price <= 0 or price * quantity < config.min_notional:
                continue
            targets.append(Quote(side, price, quantity, level))
            remaining -= quantity
    return targets
