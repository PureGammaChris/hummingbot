import unittest
from decimal import Decimal as D
from types import SimpleNamespace as NS

from pgmm.live_fill_time import native_execution_time_ms


class FillTimeTests(unittest.TestCase):
    def setUp(self):
        side = NS(name="BUY")
        self.update = NS(trade_id="t", client_order_id="c", exchange_order_id="e", trading_pair="X-Y",
                         fill_price=D(2), fill_base_amount=D(4), fill_timestamp=1.999)
        tracked = NS(order_fills={"t": self.update}, trade_type=side, exchange_order_id="e")
        self.orders = {"c": tracked}
        self.venue = NS(name="maker", _order_tracker=NS(fetch_tracked_order=self.orders.get,
                        fetch_cached_order=lambda cid: None, fetch_lost_order=lambda client_order_id: None))
        self.event = NS(order_id="c", exchange_trade_id="t", exchange_order_id="e", trading_pair="X-Y",
                        trade_type=side, price=D(2), amount=D(4), timestamp=2.002)
        self.order = NS(client_id="c", exchange_id="e", symbol="X-Y", venue="maker", side="buy")

    def test_delayed_callback_uses_exchange_clock_on_other_side_of_cutoff(self):
        stamp = native_execution_time_ms(self.venue, self.event, self.order)
        self.assertEqual(stamp, 1999)
        self.assertLess(stamp, 2000)
        self.assertGreater(self.event.timestamp * 1000, 2000)

    def test_missing_native_update_returns_no_proof(self):
        self.orders.clear()
        self.assertIsNone(native_execution_time_ms(self.venue, self.event, self.order))

    def test_inconsistent_native_identity_or_terms_always_fail(self):
        for attr, bad in (("trade_id", "other"), ("client_order_id", "other"), ("exchange_order_id", "other"),
                          ("trading_pair", "X-Z"), ("fill_price", D(1)), ("fill_base_amount", D(5)),
                          ("fill_timestamp", float("nan"))):
            with self.subTest(attr=attr):
                orig = getattr(self.update, attr)
                setattr(self.update, attr, bad)
                with self.assertRaises(ValueError):
                    native_execution_time_ms(self.venue, self.event, self.order)
                setattr(self.update, attr, orig)

    def test_recovered_trade_update_survives_order_leaving_active_tracker(self):
        closed = self.orders.pop("c")
        tracker = self.venue._order_tracker
        for storage in ("cache", "lost"):
            with self.subTest(storage=storage):
                tracker.fetch_cached_order = lambda cid: closed if storage == "cache" else None
                tracker.fetch_lost_order = lambda client_order_id: closed if storage == "lost" else None
                self.assertEqual(native_execution_time_ms(self.venue, self.event, self.order), 1999)
