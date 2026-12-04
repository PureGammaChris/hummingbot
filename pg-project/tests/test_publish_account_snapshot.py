import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from pgmm.account_audit import audit_snapshot
from pgmm.live_journal import LiveJournal

source = Path(__file__).resolve().parents[1] / "ops" / "publish_account_snapshot.py"
spec = importlib.util.spec_from_file_location("account_publisher", source)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class AccountPublisherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "accounts.json"
        self.legs = {role: dict(source="independent", reference="export-1", symbol="ETH-USDT",
                                role=role, venue=role + "-venue", subaccount="dedicated", cutoff_ms=1000,
                                base_delta="0.0020", quote_cash_delta="-4.0000")
                     for role in ("maker", "hedge")}

    def publish(self):
        for role, data in self.legs.items():
            (self.root / role).write_text(json.dumps(data))
        return publisher.publish(self.root / "maker", self.root / "hedge", self.out)

    def test_replay_preserves_inode_and_normalizes_decimals(self):
        self.assertEqual(self.publish(), "published")
        inode = self.out.stat().st_ino
        self.legs["maker"]["base_delta"] = "0.002"
        self.assertEqual(self.publish(), "unchanged")
        self.assertEqual(self.out.stat().st_ino, inode)
        self.assertEqual(json.loads(self.out.read_text())["accounts"][0]["quote_cash_delta"], "-4")

    def test_different_cutoffs_conflicts_and_scope_preserve_last_good_file(self):
        self.publish()
        original = self.out.read_bytes()
        self.legs["hedge"]["cutoff_ms"] += 1
        with self.assertRaisesRegex(ValueError, "exact UTC cutoff"):
            self.publish()
        self.legs["hedge"]["cutoff_ms"] -= 1
        self.legs["hedge"]["quote_cash_delta"] = "8"
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            self.publish()
        self.legs["hedge"]["subaccount"] = "wrong"
        with self.assertRaisesRegex(ValueError, "different account scope"):
            self.publish()
        self.assertEqual(original, self.out.read_bytes())

    def test_strictly_advancing_cutoff_and_invalid_amount(self):
        self.publish()
        for data in self.legs.values():
            data["cutoff_ms"] = 999
        with self.assertRaisesRegex(ValueError, "regressed"):
            self.publish()
        for data in self.legs.values():
            data["cutoff_ms"] = 1100
            data["reference"] = "export-2"
        self.assertEqual(self.publish(), "published")
        self.legs["maker"]["base_delta"] = "NaN"
        with self.assertRaisesRegex(ValueError, "invalid decimal"):
            self.publish()

    def test_provenance_change_and_single_leg_reference_reuse(self):
        self.publish()
        original = self.out.read_bytes()
        for data in self.legs.values():
            data["cutoff_ms"] += 1
        self.legs["maker"]["reference"] = "export-2"
        self.legs["hedge"]["base_delta"] = "0.003"
        with self.assertRaisesRegex(ValueError, "new source reference"):
            self.publish()
        self.legs["hedge"].update(source="different-custodian", reference="export-2")
        with self.assertRaisesRegex(ValueError, "statement sources"):
            self.publish()
        self.assertEqual(original, self.out.read_bytes())

    def test_invalid_existing_document_stays_in_place(self):
        self.out.write_bytes(b"null")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.out.read_bytes(), b"null")

    def test_precision_matches_worker(self):
        self.assertEqual(publisher.amount("0E-999999999"), "0")
        for unsupported in ("1e56", "1e-37"):
            with self.subTest(unsupported=unsupported), self.assertRaises(ValueError):
                publisher.amount(unsupported)

    def test_published_evidence_reconciles_against_live_journal(self):
        for data in self.legs.values():
            data.update(base_delta="0", quote_cash_delta="0")
        self.publish()
        db = self.root / "journal.sqlite"
        journal = LiveJournal(db)
        self.addCleanup(journal.close)
        result = audit_snapshot(
            db, json.loads(self.out.read_bytes()), symbol="ETH-USDT",
            maker_venue="maker-venue", maker_subaccount="dedicated",
            hedge_venue="hedge-venue", hedge_subaccount="dedicated",
            now_ms=1001, max_age_ms=2000,
        )
        self.assertTrue(result.ok, result.issues)
        self.assertEqual([leg.role for leg in result.legs], ["maker", "hedge"])
