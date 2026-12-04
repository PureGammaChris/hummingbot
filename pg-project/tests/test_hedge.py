import unittest
from dataclasses import replace
from decimal import Decimal as D

from pgmm.hedge import Exposure, FlowProfile, HedgePolicy, HedgeVenue, plan_hedge


class HedgeRoutingTests(unittest.TestCase):
    def setUp(self):
        self.venue = HedgeVenue("A", D("100"), D("101"), D("10"), D("10"), 100_000)

    def plan(self, exposure, venues=None, *, age=100, flow=FlowProfile(), policy=HedgePolicy()):
        return plan_hedge(
            exposure, [self.venue] if venues is None else venues, policy, flow,
            now_ms=100_000, exposure_since_ms=100_000 - age,
        )

    def test_small_short_is_internal_until_timeout(self):
        short = Exposure(D("-0.5"))
        self.assertEqual(self.plan(short).orders, ())
        plan = self.plan(short, age=30_000)
        self.assertEqual(plan.tier, "urgent")
        self.assertEqual((plan.orders[0].side, plan.orders[0].qty), ("buy", D("0.5")))

    def test_one_sided_outstanding_orders_dont_cancel_potential_exposure(self):
        e = Exposure(D("0"), open_maker_buys=D("5"), open_maker_sells=D("6"))
        self.assertEqual(e.bounds, (D("-6"), D("5")))
        self.assertEqual(self.plan(e).tier, "urgent")
        self.assertEqual(self.plan(e).orders, ())

    def test_existing_external_position_and_inflight_prevent_duplicate(self):
        e = Exposure(D("4"), hedge_position=D("-2"), pending_hedge_sells=D("0.3"))
        plan = self.plan(e)
        self.assertEqual(plan.tier, "partial")
        self.assertEqual(plan.orders[0].qty, D("0.7"))
        self.assertEqual(plan.residual, D("1"))
        replay = self.plan(replace(e, pending_hedge_sells=D("1")))
        self.assertEqual(replay.orders, ())

    def test_inflight_opposite_side_requires_reconciliation(self):
        e = Exposure(D("-4"), pending_hedge_sells=D("0.3"))
        self.assertEqual(self.plan(e).reason, "reconcile_pending")

    def test_pending_after_sign_change_requires_reconciliation_even_inside_budget(self):
        e = Exposure(D("-0.25"), pending_hedge_sells=D("0.1"))
        self.assertEqual(self.plan(e).reason, "reconcile_pending")

    def test_concentrated_buy_flow_accelerates_short_hedge(self):
        flow = FlowProfile(D("5"), D("0.5"), trade_count=6)
        self.assertEqual(self.plan(Exposure(D("-0.8")), flow=flow).orders[0].qty, D("0.4"))
        self.assertEqual(self.plan(Exposure(D("0.8")), flow=flow).tier, "internal")

    def test_fees_capacity_staleness_and_rounding(self):
        # B has a better raw ask, but after fees A is cheaper.
        a = replace(self.venue, buy_capacity=D("1.29"), qty_step=D("0.1"))
        b = replace(a, name="B", ask=D("100.9"), fee_bps=D("15"), ask_depth=D("2.1"), buy_capacity=None)
        venues = [
            replace(b, name="stale", timestamp_ms=97_999),
            replace(b, name="future", timestamp_ms=100_001),
            replace(b, name="halted", available=False),
            b, a,
        ]
        plan = self.plan(Exposure(D("-4")), venues)
        self.assertEqual([(o.venue, o.qty) for o in plan.orders], [("A", D("1.2")), ("B", D("2.1"))])
        self.assertEqual(plan.residual, D("-0.7"))
        self.assertEqual(plan.unallocated, D("0.7"))

    def test_sell_prefers_highest_net_price_and_enforces_minimum(self):
        b = replace(self.venue, name="B", bid=D("100.2"), fee_bps=D("10"), bid_depth=D("2.9"))
        a = replace(self.venue, min_notional=D("120"))
        plan = self.plan(Exposure(D("4")), [a, b])
        self.assertEqual([order.venue for order in plan.orders], ["B"])
        self.assertEqual(plan.unallocated, D("1.1"))

    def test_duplicate_liquidity_and_nonfinite_inputs_rejected(self):
        with self.assertRaises(ValueError):
            self.plan(Exposure(D("3")), [self.venue, self.venue])
        with self.assertRaises(ValueError):
            Exposure(D("NaN"))
