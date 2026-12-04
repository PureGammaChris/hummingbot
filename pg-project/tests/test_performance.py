import unittest
from decimal import Decimal as D

from pgmm.performance import summarize


class PerformanceTests(unittest.TestCase):
    def test_drawdown_from_open_and_turnover(self):
        stats = summarize([D("-12"), D(10), D(8)], D("350"), D("100"), duration_ms=9000)
        self.assertEqual(stats.net_pnl, D(8))
        self.assertEqual(stats.return_on_capital, D("0.08"))
        self.assertEqual(stats.max_drawdown, D(12))
        self.assertEqual(stats.max_drawdown_fraction, D("0.12"))
        self.assertEqual(stats.turnover, D("3.5"))
        self.assertEqual(stats.duration_ms, 9000)

    def test_fractional_and_absolute_maxima_can_come_from_different_peaks(self):
        stats = summarize([D(-50), D(200), D(140)], D(0), D(100))
        self.assertEqual(stats.max_drawdown, D(60))
        self.assertEqual(stats.max_drawdown_fraction, D("0.5"))
        self.assertEqual(stats.return_on_capital, D("1.4"))

    def test_losses_beyond_capital_are_visible(self):
        stats = summarize([D(-150)], D(10), D(100), duration_ms=0)
        self.assertEqual(stats.max_drawdown_fraction, D("1.5"))
        self.assertEqual(stats.return_on_capital, D("-1.5"))

    def test_empty_window(self):
        stats = summarize([], D(0), D(100))
        for val in (stats.net_pnl, stats.max_drawdown_fraction, stats.turnover):
            self.assertEqual(val, 0)
        self.assertIsNone(stats.duration_ms)

    def test_invalid_capital_notional_marks_and_time(self):
        for pnl, notional, capital, elapsed in (
            ([], D(0), D(0), 0),
            ([], D("NaN"), D(1), 0),
            ([], D(-1), D(1), 0),
            ([D("Infinity")], D(1), D(1), 1),
            ([], D(0), D(1), -1),
        ):
            with self.assertRaises(ValueError):
                summarize(pnl, notional, capital, duration_ms=elapsed)
