import unittest
from dataclasses import replace
from decimal import Decimal as D

from pgmm.quotes import BookSnapshot, OrderBook, QuoteConfig, make_quotes


def book(bid_size="10", ask_size="10"):
    return BookSnapshot(1000, 10, ((D("99.95"), D(bid_size)),), ((D("100.05"), D(ask_size)),))


class MarketDataTests(unittest.TestCase):
    def test_contiguous_absolute_updates_and_snapshot_recovery(self):
        ob = OrderBook()
        self.assertTrue(ob.reset(book()))
        self.assertTrue(ob.update(1100, 11, ((D("99.95"), D("0")), (D("99"), D("2"))), ()))
        self.assertEqual(ob.snapshot.bids, ((D("99"), D("2")),))
        self.assertFalse(ob.update(1150, 11, (), ()))
        self.assertEqual(ob.snapshot.sequence, 11)
        self.assertFalse(ob.update(1200, 13, (), ()))
        self.assertIsNone(ob.snapshot)
        self.assertFalse(ob.reset(book()))
        self.assertTrue(ob.reset(replace(book(), sequence=14, timestamp_ms=1250)))

    def test_bad_update_invalidates_book(self):
        for bad_price, bad_size in (("101", "1"), ("99", "-1"), ("NaN", "0")):
            ob = OrderBook()
            ob.reset(book())
            self.assertFalse(ob.update(1001, 11, ((D(bad_price), D(bad_size)),), ()))
            self.assertIsNone(ob.snapshot)

    def test_bad_book_and_stale_data_stop_quoting(self):
        cases = (replace(book(), asks=()), replace(book(), bids=((D("100.05"), D("2")),)),
                 replace(book(), asks=((D("102"), D("1")), (D("101"), D("1")))),
                 replace(book(), bids=((D("NaN"), D("2")),)))
        for snapshot in cases:
            self.assertEqual(make_quotes(snapshot, D(0), 1000), [])
        for now in [999, 3001]:
            self.assertEqual(make_quotes(book(), D(0), now), [])
        self.assertTrue(make_quotes(book(), D(0), 3000))


class QuoteTests(unittest.TestCase):
    def test_inventory_shifts_both_quotes_and_volatility_widens_spread(self):
        config = QuoteConfig(levels=1, volatility=D("0.3"))
        neutral = make_quotes(book(), D(0), 1000, config)
        long = make_quotes(book(), D(1), 1000, config)
        for flat, skewed in zip(neutral, long, strict=True):
            self.assertLess(skewed.price, flat.price)
        volatile = make_quotes(book(), D(0), 1000, config, volatility=D("0.4"))
        self.assertGreater(volatile[1].price - volatile[0].price, neutral[1].price - neutral[0].price)
        self.assertEqual(neutral, make_quotes(book(), D(2), 1000, replace(config, target_inventory=D(2))))

    def test_order_imbalance_changes_center(self):
        config = QuoteConfig(levels=1, imbalance_weight=D(1))
        quotes = make_quotes(book("10", "1"), D(0), 1000, config)
        balanced = make_quotes(book(), D(0), 1000, config)
        self.assertGreater(quotes[0].price, balanced[0].price)
        self.assertGreater(quotes[1].price, balanced[1].price)

    def test_all_levels_follow_venue_rules_and_combined_position_limit(self):
        config = QuoteConfig(tick_size=D("0.05"), lot_size=D("0.025"), max_inventory=D("0.23"),
                             levels=6, order_size=D("0.096"))
        quotes = make_quotes(book(), D("0.13"), 1000, config)
        self.assertEqual(sum(q.quantity for q in quotes if q.side == "buy"), D("0.100"))
        for q in quotes:
            self.assertEqual(q.price % config.tick_size, 0)
            self.assertEqual(q.quantity % config.lot_size, 0)
            self.assertGreaterEqual(q.price * q.quantity, config.min_notional)
            if q.side == "buy":
                self.assertLess(q.price, book().asks[0][0])
            else:
                self.assertGreater(q.price, book().bids[0][0])

    def test_over_limit_only_quotes_reducing_side_and_caps_liquidity(self):
        quotes = make_quotes(book("5", "0.173"), D("-8"), 1000)
        self.assertTrue(quotes)
        self.assertEqual({q.side for q in quotes}, {"buy"})
        quotes = make_quotes(book("5", "0.173"), D("8"), 1000)
        self.assertEqual({q.side for q in quotes}, {"sell"})
        self.assertEqual(sum(q.quantity for q in quotes), D("0.173"))

    def test_fees_and_minimum_order_constraints(self):
        config = QuoteConfig(cost_floor_bps=D("50"), levels=1)
        quotes = make_quotes(book(), D(0), 1000, config)
        self.assertGreaterEqual(quotes[1].price - quotes[0].price, D("1"))
        self.assertEqual(make_quotes(book(), D(0), 1000, replace(config, min_notional=D("1000"))), [])

    def test_nonfinite_inputs_fail_closed(self):
        self.assertEqual(make_quotes(book(), D("NaN"), 1000), [])
        self.assertEqual(make_quotes(book(), D(0), 1000, volatility=D("Infinity")), [])
        with self.assertRaises(ValueError):
            QuoteConfig(tick_size=D("NaN"))
