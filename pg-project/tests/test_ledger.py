from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pgmm.ledger import DuplicateEventError, Fill, Ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.fill = Fill("primary", "001", "BTC-USDT", "maker", "buy", D("2"), D("99"), D("100"), D("-0.1"))

    def test_attribution_and_external_reconciliation(self):
        with Ledger() as ledger:
            self.assertTrue(ledger.record_fill(self.fill))
            hedge_fill = Fill("external", "001", "BTC-USDT", "hedge", "sell", D("1.5"),
                              D("102"), D("103"), D("0.5"))
            ledger.record_fill(hedge_fill)
            for category, amount in [("funding", "-0.2"), ("borrowing", "0.3"),
                                     ("operating", "0.6"), ("service_income", "1")]:
                ledger.record_cash("BTC-USDT", category + "-01", category, D(amount))
            state = ledger.snapshot("BTC-USDT", D("104"))
            self.assertEqual(state.maker_spread, D("2"))
            self.assertEqual(state.hedge_execution, D("-1.5"))
            self.assertEqual(state.maker_inventory_pnl, D("8"))
            self.assertEqual(state.hedge_inventory_pnl, D("-1.5"))
            self.assertEqual(state.fees, D("0.4"))
            self.assertEqual(state.cash, D("-45.5"))
            self.assertEqual(state.net_position, D("0.5"))
            self.assertEqual(state.net_pnl, D("6.5"))
            self.assertEqual(state.net_pnl, state.maker_spread + state.hedge_execution +
                             state.inventory_pnl - state.fees + state.funding -
                             state.borrowing - state.operating + state.service_income)
            self.assertTrue(ledger.reconcile("BTC-USDT", D("104"), D("2"), D("-1.5"), expected_cash=D("-45.5")).ok)
            report = ledger.reconcile("BTC-USDT", D("104"), D("1.9"), D("-1.5"), expected_cash=D("-45.4"))
            self.assertFalse(report.ok)
            self.assertEqual(report.maker_difference, D("0.1"))
            self.assertEqual(report.cash_difference, D("-0.1"))
            self.assertEqual(ledger.snapshot("ETH-USDT", D("100")).net_pnl, D("0"))

    def test_reopen_replay_conflict_and_concurrent_writers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.sqlite"
            with Ledger(path) as ledger:
                ledger.record_cash("BTC-USDT", "wire1", "funding", D("1"))
            def book(_):
                with Ledger(path) as ledger:
                    return ledger.record_fill(self.fill)
            with ThreadPoolExecutor(4) as workers:
                self.assertEqual(sum(workers.map(book, range(8))), 1)
            with Ledger(path) as ledger:
                self.assertFalse(ledger.record_cash("BTC-USDT", "wire1", "funding", D("1.00")))
                self.assertFalse(ledger.record_fill(replace(self.fill, price=D("99.00"))))
                with self.assertRaises(DuplicateEventError):
                    ledger.record_fill(replace(self.fill, quantity=D("3")))
                with self.assertRaises(DuplicateEventError):
                    ledger.record_cash("BTC-USDT", "wire1", "funding", D("2"))
                self.assertEqual(ledger.snapshot("BTC-USDT", D("100")).net_pnl, D("3.1"))

    def test_invalid_fill_cannot_affect_previous_state(self):
        with Ledger() as ledger:
            for field, value in [("mid", D("NaN")), ("fee", D("Infinity")),
                                 ("price", 99.5), ("quantity", D("-1")), ("role", "invalid")]:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    ledger.record_fill(replace(self.fill, **{field: value}))
            self.assertEqual(ledger.snapshot("BTC-USDT", D("100")).cash, D("0"))

    def test_smallest_supported_quantity_times_large_price_is_exact(self):
        with Ledger() as ledger:
            fill = replace(self.fill, quantity=D("0.100000000000000001"), price=D("999999999999999999.000000000000000001"), fee=0)
            ledger.record_fill(fill)
            snapshot = ledger.snapshot("BTC-USDT", D("999999999999999999"))
            self.assertEqual(snapshot.net_pnl, D("-0.000000000000000000100000000000000001"))


if __name__ == "__main__":
    unittest.main()
