import json
import sqlite3
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from pgmm.ledger import Fill, Ledger


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "trades #1.sqlite"

    def run_monitor(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "pgmm.monitor", "--db", str(self.path),
             "--symbol", "BTC-USDT", "--mark", "105", *args],
            text=True, capture_output=True, check=False,
        )

    def test_live_writer_read_and_mismatch(self):
        with Ledger(self.path) as writer:
            writer.record_fill(Fill("venue", "a1", "BTC-USDT", "maker", "buy",
                                    Decimal("0.25"), Decimal("99"), Decimal("100")))
            before = writer.snapshot("BTC-USDT", Decimal("105"))
            result = self.run_monitor("--expected-maker", "0.25", "--expected-hedge", "0", "--expected-cash", "-24.75")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["snapshot"]["net_pnl"], "1.50")
            self.assertTrue(report["reconciliation"]["ok"])
            mismatch = self.run_monitor("--expected-maker", "0", "--expected-hedge", "0")
            self.assertEqual(mismatch.returncode, 1)
            self.assertEqual(json.loads(mismatch.stdout)["reconciliation"]["maker_difference"], "0.25")
            self.assertEqual(before, writer.snapshot("BTC-USDT", Decimal("105")))
            with Ledger(self.path, read_only=True) as reader, self.assertRaises(sqlite3.OperationalError):
                reader.record_cash("BTC-USDT", "denied", "funding", 1)

    def test_missing_or_unrelated_db(self):
        missing = self.run_monitor()
        self.assertEqual(missing.returncode, 2)
        self.assertIn("error", json.loads(missing.stderr))
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"invalid database")
        self.assertEqual(self.run_monitor().returncode, 2)
        self.assertEqual(self.path.read_bytes(), b"invalid database")

    def test_unknown_symbol_and_partial_expectations(self):
        with Ledger(self.path):
            result = self.run_monitor()
            self.assertEqual(result.returncode, 2)
            self.assertIn("no booked activity", json.loads(result.stderr)["error"])
        self.assertEqual(self.run_monitor("--expected-maker", "0.25").returncode, 2)


if __name__ == "__main__":
    unittest.main()
