import sqlite3
import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from pgmm.account_audit import AccountAuditCursor, audit_snapshot
from pgmm.ledger import Fill
from pgmm.live_journal import LiveJournal
from pgmm.recover import recover


class AccountAuditTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "account.sqlite"
        self.journal = LiveJournal(self.path)
        self.addCleanup(self.journal.close)
        self.cursor = AccountAuditCursor()
        self.config = dict(symbol="X-Y", maker_venue="A", maker_subaccount="deskA",
                           hedge_venue="B", hedge_subaccount="deskB", max_age_ms=100,
                           cursor=self.cursor)

    def statement(self, cutoff=150, maker=("0", "0"), hedge=("0", "0"), reference=None):
        return dict(reference=reference or f"s-{cutoff}", source="independent-test", symbol="X-Y",
                    cutoff_ms=cutoff, accounts=[
                        dict(role=role, venue=venue, subaccount=desk, cutoff_ms=cutoff,
                             base_delta=amounts[0], quote_cash_delta=amounts[1])
                        for role, venue, desk, amounts in (("maker", "A", "deskA", maker),
                                                          ("hedge", "B", "deskB", hedge))])

    def audit(self, stmt, now=160, **kwargs):
        config = dict(self.config, **kwargs)
        return audit_snapshot(self.path, stmt, now_ms=now, **config)

    def book(self, cid="m", execution_time=130, callback_time=160, role="maker", quantity=D(".99"), fee=D("1.05")):
        venue, side = ("A", "buy") if role == "maker" else ("B", "sell")
        self.journal.begin(cid, venue, "X-Y", role, side, D(1), D(100), 100)
        self.journal.accept(cid, "external-" + cid)
        fill = Fill(venue, "trade-" + cid, "X-Y", role, side, quantity, D(100), D(100), fee, callback_time)
        self.journal.record_fill(cid, fill, gross_quantity=D(1), execution_time_ms=execution_time)
        return fill

    def test_native_and_late_execs_across_cutoff_and_batching(self):
        self.book()  # Buy gross 1, receive 0.99 base and pay 100.05 quote incl fees.
        self.book("h", 155, 180, "hedge", D(1), D(".2"))
        stmt = self.statement(maker=("0.99", "-100.05"))
        catchup = self.audit(stmt, max_rows=1)
        self.assertFalse(catchup.ok or catchup.broken)
        self.assertTrue(self.audit(stmt, max_rows=1).ok)
        next_stmt = self.statement(155, ("0.99", "-100.05"), ("-1", "99.8"))
        self.assertTrue(self.audit(next_stmt).ok)
        self.book("m2", 145, 200)
        drift = self.audit(next_stmt)
        self.assertTrue(drift.broken)
        self.assertEqual(drift.legs[0].quote_difference, D("-100.05"))

    def test_drift_grace_survives_fresh_cutoffs_and_each_leg_is_checked(self):
        self.book()
        self.book("h", 130, 150, "hedge", D(".99"), D("-1.05"))
        early = self.audit(self.statement(), 151, settlement_grace_ms=10)
        self.assertFalse(early.ok or early.broken)
        late = self.audit(self.statement(162), 162, settlement_grace_ms=10)
        self.assertTrue(late.broken)  # aggregate net base and cash happen to be zero
        self.assertEqual(late.legs[1].quote_difference, D("100.05"))
        self.assertTrue(self.audit(self.statement(163), now=163, base_tolerance=D("1"),
                                   quote_tolerance=D("100.06")).ok)

    def test_wrong_identity_fee_scope_cutoff_or_stale(self):
        for key, value in [("role", "hedge"), ("venue", "wrong"), ("subaccount", "wrong"),
                           ("unconverted_fees", [{"token":"KCS", "amount":"0.1"}]), ("cutoff_ms", 149)]:
            with self.subTest(key=key):
                s = self.statement()
                s["accounts"][0][key] = value
                self.assertTrue(self.audit(s).broken)
        for now in [149, 251]:
            stale = self.audit(self.statement(), now)
            self.assertFalse(stale.broken or stale.ok)
        self.assertTrue(self.audit(self.statement()).ok)

    def test_economic_equivalence_and_immutable_references(self):
        self.assertTrue(self.audit(self.statement()).ok)
        self.assertTrue(self.audit(self.statement(maker=("-0.00", "0.0000"))).ok)
        self.assertTrue(self.audit(self.statement(151)).ok)
        self.assertTrue(self.audit(self.statement(152, reference="s-150")).broken)
        past = self.audit(self.statement(149))
        self.assertFalse(past.ok or past.broken)
        self.assertTrue(self.audit(self.statement(151, maker=("1", "0"))).broken)

    def test_missing_native_proof_needs_independent_checkpoint_or_native_receipt(self):
        fill = self.book(execution_time=None)
        s = self.statement(150, maker=("0.99", "-100.05"))
        self.assertTrue(self.audit(s).broken)
        self.assertEqual(self.journal.fill_timestamp_ms("A", "X-Y", fill.trade_id), 160)
        self.assertIsNone(self.journal.native_execution_ms("A", "X-Y", fill.trade_id))
        self.journal.record_fill("m", fill, gross_quantity=D(1), execution_time_ms=130)
        self.assertTrue(self.audit(s).ok)
        with self.assertRaises(ValueError):
            self.journal.record_fill("m", fill, gross_quantity=D(1), execution_time_ms=132)

    def test_independent_baseline_covers_legacy_then_checks_post_checkpoint_receipts(self):
        fill = self.book(execution_time=None)
        prior = self.statement(165, maker=("0.99", "-100.05"))
        for row in prior["accounts"]:
            row["open_client_ids"] = []
        prior.update(mark="100", fills=[], orders=[
            dict(client_id="m", venue="A", subaccount="deskA", exchange_id="external-m", cum_qty="1", status="filled")
        ])
        recover(self.journal, prior, apply=True)
        self.assertTrue(self.audit(self.statement(170, ("0.99", "-100.05")), 171).ok)
        with self.assertRaisesRegex(ValueError, "contradicts"):
            self.journal.record_fill("m", fill, gross_quantity=D(1), execution_time_ms=167)
        self.book("m2", 162, 178)
        self.assertTrue(self.audit(self.statement(175, ("1.98", "-200.10")), 180).broken)

    def test_read_only_observation_while_writer_owns_journal(self):
        stat = self.path.stat()
        self.assertTrue(self.audit(self.statement()).ok)
        self.assertEqual(self.path.stat().st_mtime_ns, stat.st_mtime_ns)
        missing = self.path.with_name("absent.db")
        unavailable = audit_snapshot(missing, self.statement(), now_ms=160, **self.config)
        self.assertFalse(unavailable.ok or unavailable.broken)
        self.assertFalse(missing.exists())

    def test_orphaned_fill_and_future_execution_do_not_clear_trading(self):
        self.book(execution_time=200)
        future = self.audit(self.statement())
        self.assertFalse(future.ok or future.broken)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM live_matches WHERE client_id='m'")
        self.assertTrue(self.audit(self.statement(), now=205).broken)

    def test_maturing_heap_uses_same_per_call_work_budget_as_new_rows(self):
        for index in range(5):
            self.book(f"m{index}", execution_time=151)
        zero = self.statement(150)
        for _ in range(2):
            pause = self.audit(zero, max_rows=2)
            self.assertFalse(pause.ok or pause.broken)
        self.assertTrue(self.audit(zero, max_rows=2).ok)
        after = self.statement(151, ("4.95", "-500.25"))
        for _ in range(2):
            pause = self.audit(after, max_rows=2)
            self.assertFalse(pause.ok or pause.broken)
        self.assertTrue(self.audit(after, max_rows=2).ok)

    def test_full_buffer_keeps_unread_rows_and_blocks_until_cutoff_advances(self):
        cursor = AccountAuditCursor(max_deferred_rows=2)
        for index, ts in enumerate([155, 156, 157, 140]):
            self.book(f"m{index}", execution_time=ts)
        # The last (late-arriving) fill is eligible, but the row budget cannot
        # skip ahead through unexamined receipts and affirm the zero snapshot.
        for _ in range(2):
            pause = self.audit(self.statement(150), cursor=cursor, max_rows=5)
            self.assertFalse(pause.ok or pause.broken)
        self.assertTrue(self.audit(self.statement(155, ("1.98", "-200.10")), cursor=cursor, max_rows=5).ok)
        self.assertTrue(self.audit(self.statement(160, ("3.96", "-400.20")), cursor=cursor, max_rows=5).ok)
