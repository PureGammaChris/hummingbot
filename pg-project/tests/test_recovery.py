import copy
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pgmm.live_journal import LiveJournal
from pgmm.recover import recover


class StatementRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "live.sqlite"
        self.journal = LiveJournal(self.path)
        self.addCleanup(self.journal.close)
        self.assertTrue(self.journal.authorize_start())
        self.journal.begin("m1", "A", "X-Y", "maker", "buy", D(2), D(100), 100)
        self.journal.halt("crash after submission")
        self.statement = {
            "reference": "s1", "source": "test drop copy", "symbol": "X-Y",
            "cutoff_ms": 150, "mark": "99",
            "accounts": [
                {"role": "maker", "venue": "A", "subaccount": "a", "open_client_ids": [],
                 "base_delta": "0.99", "quote_cash_delta": "-99.01"},
                {"role": "hedge", "venue": "B", "subaccount": "b", "open_client_ids": [],
                 "base_delta": "0", "quote_cash_delta": "0"}],
            "fills": [
                {"client_id": "m1", "venue": "A", "subaccount": "a", "event_type": "trade",
                 "exec_id": "t1", "side": "buy", "last_qty": "1", "last_px": "99",
                 "base_fee": "0.01", "quote_fee": "0.01", "reference_mid": "100", "timestamp_ms": 120}],
            "orders": [
                {"client_id": "m1", "venue": "A", "subaccount": "a", "exchange_id": "ex1",
                 "cum_qty": "1", "status": "cancelled"}],
        }

    def test_dry_run_then_commit_and_no_reference_reuse(self):
        preview = recover(self.journal, self.statement)
        self.assertFalse(preview["applied"])
        self.assertEqual(self.journal.halt_reason(), "crash after submission")
        self.assertEqual(self.journal.active_orders()[0].filled_quantity, D(0))
        commit = recover(self.journal, self.statement, apply=True)
        self.assertEqual(preview["sha256"], commit["sha256"])
        self.assertIsNone(self.journal.halt_reason())
        self.assertEqual(self.journal.get_order("m1").filled_quantity, D(1))
        self.assertEqual(self.journal.snapshot("X-Y", D(99)).cash, D("-99.01"))
        self.journal.halt("new incident")
        with self.assertRaisesRegex(ValueError, "already applied"):
            recover(self.journal, self.statement, apply=True)
        self.assertEqual(self.journal.halt_reason(), "new incident")

    def test_mismatch_rolls_back_even_when_net_cross_account_cash_matches(self):
        self.statement["accounts"][0]["quote_cash_delta"] = "-99.02"
        self.statement["accounts"][1]["quote_cash_delta"] = "0.01"
        with self.assertRaisesRegex(ValueError, "balance deltas"):
            recover(self.journal, self.statement, apply=True)
        self.assertEqual(self.journal.active_orders()[0].status, "pending")
        self.assertEqual(self.journal.snapshot("X-Y", D(99)).net_position, D(0))
        self.assertIsNotNone(self.journal.halt_reason())

    def test_incomplete_and_unsupported_statement_rejected(self):
        for section, key, value in [
            ("orders", "cum_qty", "0"), ("accounts", "open_client_ids", ["still-open"]),
            ("fills", "event_type", "trade_cancel"), ("fills", "subaccount", "wrong"),
            ("fills", "timestamp_ms", 200), ("fills", "last_qty", 1.0),
        ]:
            with self.subTest(key=key):
                stmt = copy.deepcopy(self.statement)
                stmt[section][0][key] = value
                with self.assertRaises(ValueError):
                    recover(self.journal, stmt, apply=True)
                self.assertEqual(self.journal.active_orders()[0].filled_quantity, D(0))

    def test_history_requires_one_grant_even_with_all_orders_closed(self):
        self.assertFalse(self.journal.authorize_start())
        recover(self.journal, self.statement, apply=True)
        self.assertTrue(self.journal.authorize_start())
        self.assertFalse(self.journal.authorize_start())
        # Clean shutdown still requires fresh independent account snapshots.
        stmt = dict(self.statement, reference="s2", cutoff_ms=160, fills=[], orders=[])
        recover(self.journal, stmt)
        self.assertFalse(self.journal.authorize_start())
        recover(self.journal, stmt, apply=True)
        self.journal.close()
        self.journal = LiveJournal(self.path)
        self.addCleanup(self.journal.close)
        self.assertTrue(self.journal.authorize_start())
        self.assertFalse(self.journal.authorize_start())

    def test_new_halt_or_late_execution_invalidates_unused_authorization(self):
        recover(self.journal, self.statement, apply=True)
        self.journal.halt("new discrepancy")
        self.assertFalse(self.journal.authorize_start())
        stmt = dict(self.statement, reference="s2", cutoff_ms=160, fills=[], orders=[])
        recover(self.journal, stmt, apply=True)
        from pgmm.ledger import Fill
        self.journal.record_fill("m1", Fill("A", "t2", "X-Y", "maker", "buy", D(1), D(100), D(99), D(0), 161))
        self.assertFalse(self.journal.authorize_start())

    def test_failed_later_statement_invalidates_grant_and_older_cutoff(self):
        recover(self.journal, self.statement, apply=True)
        mismatch = copy.deepcopy(self.statement)
        mismatch.update(reference="s3", cutoff_ms=190, fills=[], orders=[])
        mismatch["accounts"][0]["open_client_ids"] = ["unknown-order"]
        with self.assertRaisesRegex(ValueError, "open orders"):
            recover(self.journal, mismatch, apply=True)
        self.assertFalse(self.journal.authorize_start())
        older = dict(self.statement, reference="s2", cutoff_ms=180, fills=[], orders=[])
        with self.assertRaisesRegex(ValueError, "stale cutoff"):
            recover(self.journal, older, apply=True)
        self.assertEqual(self.journal.snapshot("X-Y", D(99)).cash, D("-99.01"))
        current = dict(older, reference="s4", cutoff_ms=195)
        recover(self.journal, current, apply=True)
        self.assertTrue(self.journal.authorize_start())

    def test_missing_terminal_proof_even_if_positions_and_cash_offset_exactly(self):
        # Local cancels without fills are economically indistinguishable from two
        # missed opposite executions at the same price on a zero-fee mock venue.
        recover(self.journal, self.statement, apply=True)
        self.assertTrue(self.journal.authorize_start())
        for cid, side in [("m2", "sell"), ("m3", "buy")]:
            self.journal.begin(cid, "A", "X-Y", "maker", side, D(1), D(100), 151)
            self.journal.accept(cid, "ex-" + cid)
            self.journal.finish(cid, "cancelled")
        stmt = dict(self.statement, reference="s2", cutoff_ms=165, fills=[], orders=[])
        with self.assertRaisesRegex(ValueError, "terminal record"):
            recover(self.journal, stmt, apply=True)
        self.assertFalse(self.journal.authorize_start())
        stmt["orders"] = [
            {"client_id": cid, "venue": "A", "subaccount": "a", "cum_qty": "0",
             "status": "cancelled", "exchange_id": "ex-" + cid} for cid in ("m2", "m3")
        ]
        recover(self.journal, stmt, apply=True)
        self.assertTrue(self.journal.authorize_start())

    def test_terminal_summary_must_be_refreshed_on_late_receipt(self):
        from pgmm.ledger import Fill
        recover(self.journal, self.statement, apply=True)
        self.journal.record_fill("m1", Fill("A", "t2", "X-Y", "maker", "buy", D(1), D(99), D(99), D(0), 155))
        stmt = copy.deepcopy(self.statement)
        stmt.update(reference="s2", cutoff_ms=165, fills=[], orders=[])
        stmt["accounts"][0].update(base_delta="1.99", quote_cash_delta="-198.01")
        with self.assertRaisesRegex(ValueError, "terminal record"):
            recover(self.journal, stmt, apply=True)
        stmt["orders"] = [dict(self.statement["orders"][0], status="filled", cum_qty="2")]
        recover(self.journal, stmt, apply=True)
        self.assertTrue(self.journal.authorize_start())

    def test_future_cutoff_or_wrong_account_cannot_establish_new_watermark(self):
        recover(self.journal, self.statement, apply=True)
        wrong = copy.deepcopy(self.statement)
        wrong["accounts"][0]["subaccount"] = "other"
        wrong.update(reference="s2", cutoff_ms=1000)
        with self.assertRaisesRegex(ValueError, "identity"):
            recover(self.journal, wrong, apply=True)
        future = dict(self.statement, reference="future", cutoff_ms=2**63-1)
        with self.assertRaisesRegex(ValueError, "snapshot"):
            recover(self.journal, future, apply=True)
        recover(self.journal, dict(self.statement, reference="s3", cutoff_ms=160), apply=True)
        self.assertTrue(self.journal.authorize_start())

    def test_live_start_consumes_stale_and_future_grants(self):
        recover(self.journal, self.statement, apply=True)
        self.assertFalse(self.journal.authorize_start(now_ms=200, max_age_ms=49))
        self.assertFalse(self.journal.authorize_start(now_ms=200, max_age_ms=50))
        next_stmt = dict(self.statement, reference="s2", cutoff_ms=210, fills=[], orders=[])
        recover(self.journal, next_stmt, apply=True)
        self.assertFalse(self.journal.authorize_start(now_ms=209, max_age_ms=10))
        self.assertFalse(self.journal.authorize_start(now_ms=210, max_age_ms=10))
        recover(self.journal, dict(next_stmt, reference="s3", cutoff_ms=220), apply=True)
        self.assertTrue(self.journal.authorize_start(now_ms=230, max_age_ms=10))
        self.assertFalse(self.journal.authorize_start(now_ms=230, max_age_ms=10))

    def test_verified_local_abandonment_needs_no_external_order_but_contradiction_fails(self):
        recover(self.journal, self.statement, apply=True)
        self.assertTrue(self.journal.authorize_start())
        self.journal.begin("never", "A", "X-Y", "maker", "buy", D(1), D(100), 160)
        self.journal.abandon_unsent("never")
        stmt = dict(self.statement, reference="s2", cutoff_ms=180, fills=[], orders=[])
        recover(self.journal, stmt, apply=True)
        self.assertTrue(self.journal.authorize_start())
        false_report = dict(self.statement["orders"][0], client_id="never", exchange_id=None,
                            status="rejected", cum_qty="0")
        with self.assertRaisesRegex(ValueError, "locally abandoned"):
            recover(self.journal, dict(stmt, reference="s3", cutoff_ms=190, orders=[false_report]), apply=True)

    def test_inconsistent_account_evidence_cannot_issue_grant(self):
        for field, value in (("cutoff_ms", 149), ("unconverted_fees", [{"asset": "KCS", "amount": "0.1"}])):
            with self.subTest(field=field):
                stmt = copy.deepcopy(self.statement)
                stmt["accounts"][1][field] = value
                with self.assertRaises(ValueError):
                    recover(self.journal, stmt, apply=True)
                self.assertFalse(self.journal.authorize_start())
                self.assertIsNone(self.journal.fill_mid("A", "X-Y", "t1"))
        for row in self.statement["accounts"]:
            row.update(cutoff_ms=150, unconverted_fees=[])
        recover(self.journal, self.statement, apply=True)
        self.assertTrue(self.journal.authorize_start())

    def test_report_reconciles_trading_cash_separately_from_nontrade_postings(self):
        self.journal._ledger.record_cash("X-Y", "external-service-income", "service_income", D("3"), 110)
        self.journal._ledger.record_cash("X-Y", "borrow-charge", "borrowing", D("0.25"), 111)
        recover(self.journal, self.statement, apply=True)
        self.assertEqual(self.journal.snapshot("X-Y", D(99)).cash, D("-96.26"))

    def test_recovery_cannot_advance_past_unattributed_or_foreign_receipts(self):
        from pgmm.ledger import Fill
        # Standalone ledger shares the fill schema. Its execution has no live
        # order and must never become part of a trusted live checkpoint.
        self.journal._ledger.record_fill(Fill("A", "other", "OTHER-Y", "maker", "buy",
                                               D(1), D(99), D(99), D(0), 125))
        with self.assertRaisesRegex(ValueError, "attribution"):
            recover(self.journal, self.statement, apply=True)
        self.assertFalse(self.journal.authorize_start())
        self.assertIsNone(self.journal.fill_mid("A", "X-Y", "t1"))

    def test_delayed_callback_can_be_reconciled_at_earlier_native_cutoff(self):
        from pgmm.ledger import Fill
        # Legacy receipt arrived after the cutoff. A matching authoritative
        # execution report establishes that it was executed before that cutoff.
        self.journal.record_fill("m1", Fill("A", "t1", "X-Y", "maker", "buy", D(".99"), D(99),
                                            D(100), D("1"), 170), gross_quantity=D(1))
        with self.assertRaises(ValueError):
            recover(self.journal, dict(self.statement, fills=[]), apply=True)
        recover(self.journal, self.statement, apply=True)
        self.assertEqual(self.journal.fill_timestamp_ms("A", "X-Y", "t1"), 170)
        self.assertEqual(self.journal.native_execution_ms("A", "X-Y", "t1"), 120)

    def test_upgrade_requires_fresh_verification_before_using_old_global_cursor(self):
        import sqlite3
        recover(self.journal, self.statement, apply=True)
        self.journal.close()
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE live_audit_baselines RENAME TO prior_schema")
            db.execute("""CREATE TABLE live_audit_baselines (
                reference TEXT PRIMARY KEY, cutoff_ms INTEGER NOT NULL, fill_rowid INTEGER NOT NULL)""")
            db.execute("""INSERT INTO live_audit_baselines SELECT reference,cutoff_ms,fill_rowid FROM prior_schema""")
            db.execute("DROP TABLE prior_schema")
        self.journal = LiveJournal(self.path)
        self.addCleanup(self.journal.close)
        self.assertFalse(self.journal.authorize_start())
        recover(self.journal, dict(self.statement, reference="v2", cutoff_ms=160, fills=[], orders=[]), apply=True)
        self.assertTrue(self.journal.authorize_start())
        self.assertEqual(self.journal.snapshot("X-Y", D(99)).cash, D("-99.01"))
