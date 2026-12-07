import unittest
from dataclasses import dataclass
from decimal import Decimal as D

from pgmm.live_hedge_policy import LiveHedgeRetention, cap_target, hedge_target, maker_capacity


@dataclass
class Order:
    role: str
    side: str
    remaining: D


class LiveHedgeRetentionTests(unittest.TestCase):
    def decide(self, net, *orders, **overrides):
        inputs = dict(net=D(net), orders=orders, dust=D(".0001"), hard_limit=D(".03"),
                      age_ms=10, draining=False, retention=LiveHedgeRetention(D(".015"), D(".5"), 3000))
        return hedge_target(**(inputs | overrides))

    def test_default_immediate_and_symmetric_partial(self):
        self.assertEqual(self.decide(".001", retention=None), ("immediate", D(".001")))
        self.assertEqual(self.decide(".015"), ("internal", D(0)))
        self.assertEqual(self.decide("-.02"), ("partial", D("-.01")))
        self.assertEqual(self.decide(".03"), ("urgent", D(".03")))

    def test_open_orders_promote_urgency_and_never_become_a_hedge(self):
        pending = Order("maker", "buy", D(".029"))
        self.assertEqual(self.decide("0", pending), ("flat", D(0)))
        self.assertEqual(self.decide(".001", pending), ("urgent", D(".001")))
        self.assertEqual(self.decide("-.01", Order("maker", "sell", D(".01")),
                                     Order("maker", "buy", D(".01"))), ("partial", D("-.005")))

    def test_urgency_at_max_wait_and_while_draining_or_exposure_age_unknown(self):
        self.assertEqual(self.decide(".001", age_ms=2999), ("internal", D(0)))
        for change in (dict(age_ms=3000), dict(age_ms=None), dict(draining=True)):
            self.assertEqual(self.decide(".001", **change), ("urgent", D(".001")))

    def test_outstanding_reservations_and_fees_take_precedence(self):
        self.assertEqual(cap_target(D("-.01"), D("-.0074")), D("-.0074"))
        self.assertEqual(cap_target(D("-.01"), D(".0074")), D(0))
        self.assertEqual(cap_target(D(".03"), D(0)), D(0))

    def test_validation_leaves_room_before_emergency_halt(self):
        p = LiveHedgeRetention(D(".015"), D("1"), 3000)
        for dust, hard, time in ((".02", ".03", 4000), (".001", ".015", 4000), (".001", ".03", 3000)):
            with self.assertRaises(ValueError):
                p.validate_limits(dust=D(dust), hard_limit=D(hard), hard_timeout_ms=time)
        for ratio in ("0", "1.001", "NaN"):
            with self.assertRaises(ValueError):
                LiveHedgeRetention(D(".01"), D(ratio), 3000)


class MakerCapacityTests(unittest.TestCase):
    def capacity(self, side, **changes):
        params = dict(net=D(0), net_limit=D(".01"), maker_deviation=D(0), maker_limit=D(".02"),
                      fee_bps=D(10), lot_size=D(".001"))
        return maker_capacity(side=side, **(params | changes))

    def test_base_fee_or_rebate_fits_shared_hard_limit(self):
        for side in ("buy", "sell"):
            qty = self.capacity(side)
            self.assertEqual(qty, D(".009"))
            self.assertLessEqual(qty * D("1.001"), D(".01"))
            self.assertGreater((qty + D(".001")) * D("1.001"), D(".01"))
            self.assertEqual(self.capacity(side, fee_bps=D(0)), D(".01"))

    def test_directional_local_and_net_limits(self):
        self.assertEqual(self.capacity("buy", maker_deviation=D(".0195")), D(0))
        self.assertEqual(self.capacity("sell", maker_deviation=D(".0195")), D(".009"))
        self.assertEqual(self.capacity("buy", net=D(".0105")), D(0))
        self.assertEqual(self.capacity("sell", net=D(".0105")), D(".019"))

    def test_exact_decimal_headroom_including_fractional_lots(self):
        step = D(".000000000000000001")
        self.assertEqual(self.capacity("sell", net_limit=D(".01001"), lot_size=step), D(".01"))
        self.assertEqual(self.capacity("sell", net_limit=D(".0100099999999999999"), lot_size=step),
                         D(".009999999999999999"))
