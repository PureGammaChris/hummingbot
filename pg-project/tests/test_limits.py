import unittest
from decimal import Decimal as D

from pgmm.hedge import FlowProfile, HedgePolicy
from pgmm.limits import FlowWindow, gate_quotes
from pgmm.quotes import Quote


class PortfolioQuoteTests(unittest.TestCase):
    def gate(self, quotes, *, net="0", pnl="0"):
        return gate_quotes(quotes, D(net), D("2"), D(pnl), D("10"))

    def test_either_side_can_fill_first_without_netting(self):
        quotes = [
            Quote("buy", D("99"), D("1"), 0), Quote("sell", D("101"), D("2"), 0),
            Quote("buy", D("98"), D("0.5"), 1), Quote("sell", D("102"), D("2"), 1),
        ]
        self.assertEqual(self.gate(quotes, net="1"), quotes[:2])

    def test_excessive_net_only_allows_reducing_side_within_opposite_limit(self):
        quotes = [
            Quote("sell", D("101"), D("1"), 0), Quote("buy", D("99"), D("5"), 0),
            Quote("buy", D("98"), D("0.1"), 1),
        ]
        self.assertEqual(self.gate(quotes, net="-3"), [quotes[1]])

    def test_loss_limit_inclusive(self):
        quote = Quote("sell", D("101"), D("0.1"), 0)
        self.assertEqual(self.gate([quote], pnl="-9.99"), [quote])
        self.assertEqual(self.gate([quote], pnl="-10"), [])

    def test_invalid_risk_inputs_raise(self):
        with self.assertRaises(ValueError):
            self.gate([], net="NaN")


class CustomerFlowTests(unittest.TestCase):
    def test_directional_risk_persists_despite_offsetting_other_cohort(self):
        window = FlowWindow(100)
        for i in range(3):
            window.observe("a", "buy", D("0.5"), i)
            window.observe("b", "sell", D("0.5"), i)
        a, b = window.profiles(2)
        self.assertTrue(a.adds_risk(D("-1"), HedgePolicy()))
        self.assertFalse(b.adds_risk(D("-1"), HedgePolicy()))

    def test_expiry_subtracts_volume_and_count(self):
        window = FlowWindow(100)
        window.observe("a", "buy", D("1"), 1)
        window.observe("a", "sell", D("2"), 90)
        self.assertEqual(window.profiles(100), (FlowProfile(D("1"), D("2"), 2),))
        self.assertEqual(window.profiles(101), (FlowProfile(D("0"), D("2"), 1),))
        self.assertEqual(window.profiles(190), ())

    def test_invalid_time_and_quantity_rejected(self):
        window = FlowWindow(50)
        window.profiles(10)
        with self.assertRaises(ValueError):
            window.observe("a", "sell", D("2"), 9)
        with self.assertRaises(ValueError):
            window.observe("a", "sell", D("-2"), 10)
