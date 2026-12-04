from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pgmm.ledger import DuplicateEventError, Fill
from pgmm.live_journal import LiveJournal


class JournalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "live.sqlite"
        self.journal = LiveJournal(self.path)
        self.addCleanup(lambda: self.journal.close())
        self.intent = ("o1", "maker-venue", "BASE-QUOTE", "maker", "buy", D(2), D(100), 123)
        # One base unit filled gross, 0.01 base fee; delta +0.99 base / -100 quote.
        self.fill = Fill("maker-venue", "t1", "BASE-QUOTE", "maker", "buy",
                         D(".99"), D(100), D(101), D(1), 135)

    def restart(self):
        self.journal.close()
        self.journal = LiveJournal(self.path)

    def test_before_ack_restart_partial_fill_and_late_receipt(self):
        self.assertTrue(self.journal.begin(*self.intent))
        self.restart()  # ambiguous send/ack window
        self.assertEqual(self.journal.active_orders()[0].status, "pending")
        self.assertFalse(self.journal.begin(*self.intent))
        with self.assertRaises(DuplicateEventError):
            self.journal.begin(*(*self.intent[:-1], 124))
        self.journal.record_fill("o1", self.fill, gross_quantity=D(1))
        self.journal.accept("o1", "exchange-1")  # receipt before creation ack
        self.restart()
        order = self.journal.active_orders("BASE-QUOTE")[0]
        self.assertEqual((order.exchange_id, order.remaining), ("exchange-1", D(1)))
        self.assertFalse(self.journal.record_fill("o1", self.fill, gross_quantity=D("1.00")))
        self.assertEqual(self.journal.fill_mid("maker-venue", "BASE-QUOTE", "t1"), D(101))
        self.journal.finish("o1", "cancelled")
        self.assertEqual(self.journal.active_orders(), [])
        late = replace(self.fill, trade_id="t2")
        self.journal.record_fill("o1", late, gross_quantity=D(1))
        self.assertEqual(self.journal.get_order("o1").status, "filled")
        self.journal.finish("o1", "filled")
        snap = self.journal.snapshot("BASE-QUOTE", D(101))
        self.assertEqual((snap.net_position, snap.cash, snap.fees), (D("1.98"), D(-200), D(2)))

    def test_overfill_and_conflicting_replay_roll_back_monetary_and_order_state(self):
        self.journal.begin(*self.intent)
        self.journal.record_fill("o1", self.fill, gross_quantity=D(1))
        for bad, gross in [(replace(self.fill, fee=0), D(1)), (self.fill, D("1.01")),
                           (replace(self.fill, trade_id="t2"), D("1.01"))]:
            with self.assertRaises(ValueError):
                self.journal.record_fill("o1", bad, gross_quantity=gross)
        self.assertIsNone(self.journal.fill_mid("maker-venue", "BASE-QUOTE", "t2"))
        self.assertEqual(self.journal.get_order("o1").remaining, D(1))
        self.assertEqual(self.journal.snapshot("BASE-QUOTE", D(100)).net_position, D(".99"))
        with self.assertRaises(ValueError):
            self.journal.finish("o1", "filled")

    def test_only_one_writer_and_halt_survives_restart(self):
        with self.assertRaisesRegex(RuntimeError, "already owned"):
            LiveJournal(self.path)
        self.journal.begin(*self.intent)
        self.journal.halt("missing fee conversion")
        self.journal.halt("another error")
        self.restart()
        self.assertEqual(self.journal.halt_reason(), "missing fee conversion")
        with self.assertRaises(RuntimeError):
            self.journal.begin(*("new", *self.intent[1:]))
        self.journal.record_fill("o1", self.fill, gross_quantity=D(1))
        self.journal.finish("o1", "cancelled")
