"""Trailing realized volatility for the absolute-price AS model."""

from collections import deque
from decimal import Decimal, localcontext


class RollingVolatility:
    """Root realized variance per second, in quote-price units per sqrt(second).

    Only increments with both observations inside [latest_ts-window_ms, latest_ts]
    contribute. Three distinct timestamps supply the first estimate. Multiple
    updates in the same millisecond replace the latest price at that timestamp.
    """

    def __init__(self, window_ms: int):
        if type(window_ms) is not int or window_ms <= 0:
            raise ValueError("window_ms must be a positive integer")
        self.window_ms = window_ms
        self._observations: deque[tuple[int, Decimal]] = deque()
        self._sum_squared = Decimal(0)

    def observe(self, ts: int, mid: Decimal) -> None:
        if type(ts) is not int or ts < 0:
            raise ValueError("ts must be a nonnegative integer")
        if not isinstance(mid, Decimal) or not mid.is_finite() or mid <= 0:
            raise ValueError("mid must be a finite positive Decimal")
        points = self._observations
        if points and ts < points[-1][0]:
            raise ValueError("out-of-order volatility observation")

        with localcontext() as ctx:
            ctx.prec = 96
            if points and ts == points[-1][0]:
                _, replaced = points.pop()
                if points:
                    self._sum_squared -= (replaced - points[-1][1]) ** 2
            while points and points[0][0] < ts - self.window_ms:
                _, expired = points.popleft()
                if points:
                    self._sum_squared -= (points[0][1] - expired) ** 2
            if len(points) < 2:
                self._sum_squared = Decimal(0)
            if points:
                self._sum_squared += (mid - points[-1][1]) ** 2
            points.append((ts, mid))

    def estimate(self) -> Decimal | None:
        if len(self._observations) < 3:
            return None
        elapsed_ms = self._observations[-1][0] - self._observations[0][0]
        with localcontext() as ctx:
            ctx.prec = 96
            return (self._sum_squared * 1000 / elapsed_ms).sqrt()
