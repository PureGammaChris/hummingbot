import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from pgmm.ledger import DuplicateEventError, Fill, Ledger
from pgmm.oms import PaperOMS
from pgmm.quotes import Quote
from pgmm.receipts import ReceiptJournal


class ReceiptTests(unittest.TestCase):
    def test_independent_cash_and_positions_across_restart(self):
        with TemporaryDirectory() as root, Ledger() as ledger:
            directory = Path(root)
            oms = PaperOMS(directory / "orders.sqlite")
            self.addCleanup(oms.close)
            oms.sync_quotes([Quote("buy", D("100"), D("2"), 0)], 1)
            maker, = oms.process_trade("public-1", "sell", D("100"), D("2"), 2)
            fee_bps = D("-2.5")
            ledger.record_fill(Fill("maker", maker.fill_id, "X-Y", "maker", "buy",
                                    maker.quantity, maker.price, D("101"), D("-0.05"), 2))
            ledger.record_cash("X-Y", "f1", "funding", D("-0.01"))
            hedge = Fill("lp", "receipt1", "X-Y", "hedge", "sell", D("2"), D("102"),
                         D("101"), D("0.10"), 3)
            with closing(ReceiptJournal(directory)) as journal:
                self.assertTrue(journal.record(hedge))
            with closing(ReceiptJournal(directory)) as journal:
                self.assertFalse(journal.record(replace(hedge, quantity=D("2.0"))))
                with self.assertRaises(DuplicateEventError):
                    journal.record(replace(hedge, fee=0))
                missing = journal.check(oms, ledger, "X-Y", D("101"), fee_bps)
                self.assertFalse(missing.ok)
                self.assertEqual(missing.hedge_difference, D("2"))
                self.assertEqual(missing.cash_difference, D("-203.9"))
                ledger.record_fill(hedge)
                self.assertTrue(journal.check(oms, ledger, "X-Y", D("101"), fee_bps).ok)
                wrong_fee = journal.check(oms, ledger, "X-Y", D("101"), D("1"))
                self.assertFalse(wrong_fee.ok)
                self.assertEqual(wrong_fee.cash_difference, D("0.07"))
                self.assertEqual(list(journal.fills("X-Y")), [hedge])
                self.assertEqual(list(journal.fills("OTHER")), [])
