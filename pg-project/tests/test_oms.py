import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path

from pgmm.oms import PaperOMS


@dataclass(frozen=True)
class Quote:
    side: str
    price: D
    quantity: D
    level: int = 0


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "paper.db"
        self.oms = PaperOMS(self.path)
        self.addCleanup(lambda: self.oms.close())
        self.bid = Quote("buy", D("99.00"), D("2"))
        self.ask = Quote("sell", D("101"), D("2"))

    def test_depth_partial_fill_restart_and_retry(self):
        orders = self.oms.sync_quotes([self.bid, self.ask], 10, depth={("buy", D("99")): D("3")})
        self.assertEqual(self.oms.process_trade("a", "sell", D("99"), D("2"), 11), [])
        fills = self.oms.process_trade("b", "sell", D("99"), D("2"), 12)
        self.assertEqual([(f.order_id, f.quantity) for f in fills], [(orders[0].order_id, D(1))])
        self.oms.close()
        self.oms = PaperOMS(self.path)
        self.assertEqual(orders[0].order_id, self.oms.sync_quotes([self.bid, self.ask], 13)[0].order_id)
        self.assertEqual(self.oms.process_trade("b", "sell", D("99.0"), D("2.0"), 12), fills)
        self.assertEqual(self.oms.active_orders()[0].remaining, D(1))
        self.assertEqual(self.oms.fills(), fills)
        with self.assertRaisesRegex(ValueError, "conflicting trade_id"):
            self.oms.process_trade("b", "sell", D("99"), D("5"), 12)

    def test_price_time_priority_and_finite_volume(self):
        far = Quote("sell", D(102), D(5), 0)
        early = Quote("sell", D(101), D(1), 1)
        late = Quote("sell", D(101), D(3), 2)
        first = self.oms.sync_quotes([far, early], 10, depth={("sell", D(101)): D(2)})
        orders = self.oms.sync_quotes([late, early, far], 11, depth={("sell", D(101)): D(2)})
        fills = self.oms.process_trade("t", "buy", D(102), D(5), 12)
        self.assertEqual([(f.order_id, f.price, f.quantity) for f in fills], [
            (first[1].order_id, D(101), D(1)), (orders[2].order_id, D(101), D(2)),
        ])
        self.assertEqual(self.oms.active_orders()[0].remaining, D(5))

    def test_cancel_replace_and_replay_batch(self):
        first = self.oms.sync_quotes([self.ask], 10, batch_id="tick-1")[0]
        amended = Quote("sell", D(101), D("1.5"))
        next_order = self.oms.sync_quotes([amended], 11, batch_id="tick-2")[0]
        self.assertGreater(next_order.order_id, first.order_id)
        self.oms.process_trade("t", "buy", D(102), D(3), 12)
        self.assertEqual(self.oms.sync_quotes([amended], 11, batch_id="tick-2"), [])
        with self.assertRaisesRegex(ValueError, "conflicting quote batch_id"):
            self.oms.sync_quotes([self.bid], 11, batch_id="tick-2")
        self.oms.sync_quotes([self.ask], 13)
        self.assertEqual(self.oms.sync_quotes([], 14), [])
        self.assertEqual(self.oms.process_trade("after-cancel", "buy", D(110), D(1), 15), [])

    def test_invalid_or_older_batch_preserves_orders(self):
        before = self.oms.sync_quotes([self.bid], 10)
        for quotes, timestamp in [
            ([self.bid, self.bid], 11), ([self.ask, Quote("buy", D(101), D(1))], 11),
            ([Quote("sell", D("NaN"), D(1))], 11), ([], 9),
        ]:
            with self.assertRaises(ValueError):
                self.oms.sync_quotes(quotes, timestamp, batch_id="retry")
            self.assertEqual(self.oms.active_orders(), before)
        self.assertEqual(self.oms.sync_quotes([], 11, batch_id="retry"), [])

    def test_concurrent_duplicate_print_consumes_once(self):
        self.oms.sync_quotes([self.ask], 1)

        def match(_):
            oms = PaperOMS(self.path)
            try:
                return oms.process_trade("concurrent", "buy", D(101), D(1), 2)
            finally:
                oms.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(match, range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(self.oms.fills()), 1)
        self.assertEqual(self.oms.active_orders()[0].remaining, D(1))
