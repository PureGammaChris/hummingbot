import unittest
from decimal import Decimal as D

from pgmm.live_hedge import plan_child


class DepthAwareHedgeTest(unittest.TestCase):
    def plan(self, net, **kwargs):
        inputs = dict(
            bids=[(D("99.9"), D("1.1")), (D("99.7"), D("5"))],
            asks=[(D("100.1"), D("1.1")), (D("100.3"), D("5"))],
            reference_price=D("100"), price_tick=D("0.1"), qty_step=D("0.1"),
            min_qty=D("0.2"), min_notional=D("20"), max_child_qty=D("4"),
            slippage_bps=D("50"), fee_buffer_bps=D("10"),
            available_base=D("5"), available_quote=D("1000"),
        )
        return plan_child(D(net), **(inputs | kwargs))

    def test_buy_walks_depth_and_caps_child(self):
        order = self.plan("-10")
        self.assertEqual((order.side, order.quantity, order.limit_price), ("buy", D("4"), D("100.3")))
        self.assertEqual(order.expected_vwap, (D("100.1") * D("1.1") + D("100.3") * D("2.9")) / 4)

    def test_sell_rounds_remaining_risk_down_and_only_takes_depth_in_bound(self):
        order = self.plan("5", slippage_bps=D("20"))
        self.assertEqual((order.side, order.quantity, order.limit_price), ("sell", D("1.1"), D("99.9")))
        self.assertIsNone(self.plan("0.29"))  # At the sell limit 0.2 units fall below 20 notional.
        self.assertEqual(self.plan("0.29", min_notional=D("0")).quantity, D("0.2"))

    def test_affordable_at_worst_limit_including_fee(self):
        order = self.plan("-4", available_quote=D("221"))
        self.assertEqual(order.quantity, D("2.2"))
        self.assertLessEqual(order.quantity * order.limit_price * D("1.001"), D("221"))
        order = self.plan("4", available_base=D("2.101"))
        self.assertEqual(order.quantity, D("2.0"))

    def test_tighter_limit_when_same_size_or_higher_cost_reduces_affordability(self):
        order = self.plan("-10", available_quote=D("110.30"))
        self.assertEqual((order.quantity, order.limit_price), (D("1.1"), D("100.1")))

    def test_outward_tick_rounding_then_guard_on_submitted_price(self):
        asks = [(D("100.015"), D("5"))]
        self.assertIsNone(self.plan("-4", asks=asks, slippage_bps=D("2")))
        order = self.plan("-4", asks=asks, slippage_bps=D("10"))
        self.assertEqual(order.limit_price, D("100.1"))

    def test_reject_crossed_unsorted_and_invalid_state(self):
        self.assertIsNone(self.plan("4", asks=[(D("99"), D("5"))]))
        self.assertIsNone(self.plan("4", bids=[(D("99"), D("2")), (D("99.1"), D("2"))]))
        self.assertIsNone(self.plan("-4", available_quote=D("NaN")))
        self.assertIsNone(self.plan("0"))

    def test_bad_parameters_report_configuration_error(self):
        with self.assertRaises(ValueError):
            self.plan("1", slippage_bps=D("-1"))
