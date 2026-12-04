"""Portfolio pre-trade limits and trailing customer flow by cohort."""

from collections import deque
from collections.abc import Iterable
from decimal import Decimal

from .hedge import FlowProfile
from .quotes import Quote

ZERO = Decimal("0")


def _finite(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def gate_quotes(
    quotes: Iterable[Quote],
    net_position: Decimal,
    hard_limit: Decimal,
    net_pnl: Decimal,
    loss_limit: Decimal,
) -> list[Quote]:
    """Filter a complete desired ladder against filled portfolio exposure.

    Independent buy and sell limits assume all orders on either side can fill
    first. Preserve accepted orders' original lot and notional sizing. A caller
    must retire obsolete orders before posting replacements and latch a loss
    breach for the session. Both limits are positive magnitudes.
    """
    if not all(_finite(value) for value in (net_position, hard_limit, net_pnl, loss_limit)):
        raise ValueError("portfolio inputs must be finite decimals")
    if hard_limit <= ZERO or loss_limit <= ZERO:
        raise ValueError("limits must be positive")
    if net_pnl <= -loss_limit:
        return []

    headroom = {"buy": hard_limit - net_position, "sell": hard_limit + net_position}
    allowed = []
    for quote in quotes:
        if quote.side not in headroom or not _finite(quote.quantity) or quote.quantity <= ZERO:
            raise ValueError("invalid quote side or quantity")
        if not _finite(quote.price) or quote.price <= ZERO:
            raise ValueError("invalid quote price")
        if quote.quantity <= headroom[quote.side]:
            allowed.append(quote)
            headroom[quote.side] -= quote.quantity
    return allowed


class FlowWindow:
    """Track trailing customer (taker) buy and sell fills in (now-window, now].

    The replay passes strategy-matched quantity only, with side opposite the
    maker fill. Public prints outside the strategy's fills do not enter the
    cohorts. Feed monotonically nondecreasing observation times.
    """

    def __init__(self, window_ms: int):
        if type(window_ms) is not int or window_ms <= 0:
            raise ValueError("window_ms must be a positive integer")
        self.window_ms = window_ms
        self._time_ms = -1
        self._events: deque[tuple[int, str, Decimal, Decimal]] = deque()
        self._totals: dict[str, FlowProfile] = {}

    def _advance(self, now_ms: int) -> None:
        if type(now_ms) is not int or now_ms < 0 or now_ms < self._time_ms:
            raise ValueError("flow clock must be nonnegative and monotonic")
        self._time_ms = now_ms
        while self._events and self._events[0][0] <= now_ms - self.window_ms:
            _, cohort, buys, sells = self._events.popleft()
            previous = self._totals[cohort]
            if previous.trade_count == 1:
                del self._totals[cohort]
            else:
                self._totals[cohort] = FlowProfile(
                    previous.customer_buy_qty - buys, previous.customer_sell_qty - sells,
                    previous.trade_count - 1,
                )

    def observe(self, cohort: str, side: str, quantity: Decimal, now_ms: int) -> None:
        if not isinstance(cohort, str) or not cohort or side not in ("buy", "sell"):
            raise ValueError("expected a cohort name and a customer side of buy or sell")
        if not _finite(quantity) or quantity <= ZERO:
            raise ValueError("customer fill quantity must be positive and finite")
        self._advance(now_ms)
        buys, sells = (quantity, ZERO) if side == "buy" else (ZERO, quantity)
        self._events.append((now_ms, cohort, buys, sells))
        previous = self._totals.get(cohort, FlowProfile())
        self._totals[cohort] = FlowProfile(
            previous.customer_buy_qty + buys, previous.customer_sell_qty + sells,
            previous.trade_count + 1,
        )

    def profiles(self, now_ms: int) -> tuple[FlowProfile, ...]:
        self._advance(now_ms)
        return tuple(self._totals[cohort] for cohort in sorted(self._totals))
