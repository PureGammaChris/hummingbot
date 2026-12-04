"""Holding-period performance on a fixed allocation, denominated in quote currency."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext


@dataclass(frozen=True)
class Performance:
    duration_ms: int | None
    allocated_capital: Decimal
    gross_traded_notional: Decimal
    net_pnl: Decimal
    return_on_capital: Decimal
    max_drawdown: Decimal
    max_drawdown_fraction: Decimal
    turnover: Decimal


def summarize(
    equity_changes: Sequence[Decimal],
    gross_traded_notional: Decimal,
    allocated_capital: Decimal,
    *,
    duration_ms: int | None = None,
) -> Performance:
    """Measure a closed observation window with constant allocated capital.

    Each observation is cumulative marked P&L since the window opened.
    Opening P&L is zero. Include a terminal mark even if no trade occurred.
    Gross notional sums absolute maker and hedge fill notionals during the
    same window. All returns and drawdowns are unannualized fractions.
    Drawdowns can exceed 100% if losses exceed capital. The caller supplies
    elapsed time from its replay clock when available.
    """
    for name, value in (("allocated_capital", allocated_capital),
                        ("gross_traded_notional", gross_traded_notional)):
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal")
    if allocated_capital <= 0 or gross_traded_notional < 0:
        raise ValueError("capital must be positive and gross traded notional must be nonnegative")
    if duration_ms is not None and (type(duration_ms) is not int or duration_ms < 0):
        raise ValueError("duration_ms must be a nonnegative integer")

    with localcontext() as ctx:
        ctx.prec = 96
        peak = allocated_capital
        max_drawdown = max_drawdown_fraction = net_pnl = Decimal(0)
        for net_pnl in equity_changes:
            if not isinstance(net_pnl, Decimal) or not net_pnl.is_finite():
                raise ValueError("each cumulative net P&L observation must be a finite Decimal")
            equity = allocated_capital + net_pnl
            peak = max(peak, equity)
            drawdown = peak - equity
            max_drawdown = max(max_drawdown, drawdown)
            max_drawdown_fraction = max(max_drawdown_fraction, drawdown / peak)

        return Performance(
            duration_ms=duration_ms,
            allocated_capital=allocated_capital,
            gross_traded_notional=gross_traded_notional,
            net_pnl=net_pnl,
            return_on_capital=net_pnl / allocated_capital,
            max_drawdown=max_drawdown,
            max_drawdown_fraction=max_drawdown_fraction,
            turnover=gross_traded_notional / allocated_capital,
        )
