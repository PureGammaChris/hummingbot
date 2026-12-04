"""Private UAT fixture uses synthetic order, account and execution identifiers."""

import importlib.util
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from pgmm.ledger import Fill
from pgmm.live_journal import LiveJournal

_SPEC = importlib.util.spec_from_file_location(
    "check_dropcopy", Path(__file__).resolve().parents[1] / "ops/check_dropcopy.py",
)
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)


class DropCopyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "dropcopy.jsonl"
        self.journal = Path(tmp.name) / "pg-testaccount-maker-hedge-X-Y.sqlite3"
        self.scope = tool.Scope("testaccount", "maker", "hedge", "maker", "X-Y", 1000, 4000)
        j = LiveJournal(self.journal)
        try:
            j.begin("order-private", "maker", "X-Y", "maker", "buy", D("2"), D("10"), 1100)
            j.accept("order-private", "venue-order-private")
            j.record_fill("order-private", Fill("maker", "fill-private", "X-Y", "maker", "buy",
                                               D("0.99"), D("9"), D("9"), D("0.09"), 2100), D("1"))
            j.finish("order-private", "cancelled")
        finally:
            j.close()
        common = {"8":"FIX.4.4", "35":"8", "1":"testaccount", "207":"maker", "55":"X-Y", "54":"1",
                  "11":"order-private", "37":"venue-order-private", "38":"2", "44":"10", "40":"2"}
        self.rows = [
            common | {"17":"ack", "150":"0", "39":"0", "60":"19700101-00:00:01.200", "14":"0", "151":"2"},
            common | {"17":"report-fill", "1003":"fill-private", "150":"F", "39":"1", "31":"9", "32":"1",
                      "60":"19700101-00:00:02.100", "14":"1", "151":"1", "12":"0.01", "13":"3", "479":"X"},
            common | {"17":"cancel", "150":"4", "39":"4", "11":"cancel-private", "41":"order-private",
                      "60":"19700101-00:00:03.300", "14":"1", "151":"0"},
        ]

    def check(self, rows=None, **kwargs):
        self.path.write_text("".join(json.dumps(row) + "\n" for row in (self.rows if rows is None else rows)))
        return tool.check(self.path, self.journal, self.scope, trade_id_tag="1003", **kwargs)

    def test_partial_base_fee_terminal_cancel_and_no_id_disclosure(self):
        r = self.check(require_fees=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["counts"]["fees_compared"], 1)
        self.assertEqual(r["counts"]["partial_fills"], 1)
        for key in ("fix_sha256", "journal_extract_sha256", "scope_sha256"):
            self.assertEqual(len(r[key]), 64)
        self.assertNotIn("private", json.dumps(r))
        self.assertNotIn("testaccount", json.dumps(r))

    def test_exact_transport_replay_is_idempotent_but_conflicting_duplicate_fails(self):
        self.rows.insert(2, self.rows[1] | {"43":"Y","34":"125"})
        self.assertEqual(self.check()["counts"]["identical_replays"], 1)
        self.rows[2]["31"] = "8.9"
        self.assertIn("conflicting_execution_report_replay", self.check()["errors"])

    def test_missing_fills_unknown_orders_terminal_cumulative_or_fee_fails(self):
        r = self.check([self.rows[0], self.rows[2] | {"14":"0"}])
        self.assertIn("missing_fix_fills", r["errors"])
        self.assertIn("journal_terminal_mismatch", r["errors"])
        r = self.check(self.rows + [self.rows[0] | {"17":"extra", "11":"extra", "37":"extra"}])
        self.assertIn("unexpected_fix_orders", r["errors"])
        self.rows[1]["12"] = "0.04"
        self.assertIn("fee_or_net_quantity_mismatch", self.check()["errors"])
        self.rows[2]["14"] = "0"
        self.assertIn("inconsistent_running_cumulative_quantity", self.check()["errors"])

    def test_fail_closed_unsupported_corrections_outside_scope_or_window(self):
        for overrides, code in [
            ({"150":"G"}, "unsupported_trade_correction_or_cancel"),
            ({"20":"1"}, "unsupported_trade_correction_or_cancel"),
            ({"55":"Z-Y"}, "fix_scope_mismatch"),
            ({"1":"someone-else"}, "fix_scope_mismatch"),
            ({"60":"19700101-00:00:04"}, "fix_outside_window"),
        ]:
            with self.subTest(code=code):
                r = self.check([self.rows[0], self.rows[1] | overrides, self.rows[2]])
                self.assertIn(code, r["errors"])

    def test_full_fill_and_venue_rejection(self):
        j = LiveJournal(self.journal)
        try:
            j.begin("second", "maker", "X-Y", "maker", "sell", D("3"), D("8"), 1100)
            j.accept("second", "s2")
            j.record_fill("second", Fill("maker", "f2", "X-Y", "maker", "sell",
                                         D("3"), D("9"), D("9"), D("0.1"), 2400))
            j.begin("rejected", "maker", "X-Y", "maker", "sell", D("3"), D("8"), 1200)
            j.finish("rejected", "rejected")
        finally:
            j.close()
        base = self.rows[0] | {"54":"2","38":"3","44":"8"}
        self.rows.extend([
            base | {"11":"second","37":"s2","17":"report2","1003":"f2","150":"F","39":"2",
                    "14":"3","151":"0","32":"3","31":"9","13":"3","12":"0.1","479":"Y"},
            base | {"11":"rejected","37":"NONE","17":"reject","150":"8","39":"8","14":"0","151":"0"},
        ])
        result = self.check(require_fees=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["counts"]["completing_fills"], 1)

    def test_unavailable_or_unsupported_fees(self):
        for key in ("12","13","479"):
            del self.rows[1][key]
        self.assertEqual(self.check()["counts"]["fees_unreported"], 1)
        self.assertIn("missing_fee", self.check(require_fees=True)["errors"])
        self.rows[1]["136"] = "1"
        self.assertIn("unsupported_misc_fee_group", self.check()["errors"])

    def test_missing_terminal_report_unrelated_db_and_asymmetric_order_window(self):
        self.assertIn("missing_terminal_reports", self.check(self.rows[:2])["errors"])
        j = LiveJournal(self.journal)
        try:
            j.begin("extra-intent", "maker", "X-Y", "maker", "buy", D("1"), D("10"), 1300)
        finally:
            j.close()
        self.assertIn("missing_fix_orders", self.check()["errors"])
        self.journal = self.journal.with_name("wrong.sqlite3")
        self.assertIn("journal_scope_name_mismatch", self.check()["errors"])

    def test_possdup_after_terminal_allows_resend_headers_but_preserves_economics(self):
        original = self.rows[1] | {"34": "27", "52": "19700101-00:00:02.110", "369": "73",
                                   "49": "UAT", "56": "DROP"}
        self.rows[1] = original
        duplicate = original | {"43": "Y", "52": "19700101-00:00:05.010", "122": original["52"],
                                "369": "91", "93": "3", "89": "abc"}
        self.rows.append(duplicate)
        receipt = self.check(require_fees=True)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["counts"]["reported_fills"], 1)
        self.assertEqual(receipt["counts"]["identical_replays"], 1)
        for tag, replacement in (("56", "other"), ("12", "0.2"), ("479", "Y"), ("150", "G")):
            with self.subTest(tag=tag):
                self.rows[-1] = duplicate | {tag: replacement}
                self.assertIn("conflicting_execution_report_replay", self.check()["errors"])

    def test_explicit_limit_type_and_required_trade_fields(self):
        for tag in ("17", "150", "31", "32", "1003"):
            with self.subTest(tag=tag):
                incomplete = {k: v for k, v in self.rows[1].items() if k != tag}
                self.assertFalse(self.check([self.rows[0], incomplete, self.rows[2]])["ok"])
        del self.rows[1]["40"]
        del self.rows[2]["40"]
        self.assertTrue(self.check()["ok"])
        del self.rows[0]["40"]
        self.assertIn("missing_limit_order_type", self.check()["errors"])
        self.rows[1]["40"] = "1"
        self.assertIn("unsupported_order_type_or_side", self.check()["errors"])

    def test_exec_type_and_fee_denominations(self):
        originals = list(self.rows)
        for index, override, error in (
            (1, {"150": "1"}, "unsupported_execution_lifecycle"),
            (1, {"150": "F", "39": "4"}, "unsupported_execution_lifecycle"),
            (1, {"15": "Z"}, "order_currency_mismatch"),
            (1, {"479": "Z"}, "unsupported_fee_denomination_or_type"),
            (2, {"12": "1", "13": "3", "479": "Y"}, "unsupported_non_trade_commission"),
            (2, {"12": "1", "13": "3", "479": "Z"}, "unsupported_fee_denomination_or_type"),
        ):
            with self.subTest(override=override):
                rows = list(originals)
                rows[index] = rows[index] | override
                self.assertIn(error, self.check(rows, require_fees=True)["errors"])
        inconsistent = originals[0] | {"17": "new-after-fill", "14": "1", "151": "1"}
        self.assertIn("new_status_after_trade", self.check([*originals[:2], inconsistent, originals[2]])["errors"])

    def test_fix_scope_and_mixed_database_do_not_qualify(self):
        for tag, value in (("1", "other-account"), ("207", "other-maker"), ("55", "X-Z")):
            with self.subTest(tag=tag):
                rows = [row | {tag: value} for row in self.rows]
                self.assertIn("fix_scope_mismatch", self.check(rows)["errors"])
        j = LiveJournal(self.journal)
        try:
            # Foreign ledger identity outside the window must still invalidate
            # the dedicated-account backup used for the current qualification.
            j.begin("foreign-order", "another-venue", "X-Y", "hedge", "buy", D(1), D(9), 4500)
        finally:
            j.close()
        self.assertIn("journal_scope_mismatch", self.check()["errors"])

    def prepare_abandoned_intent(self):
        j = LiveJournal(self.journal)
        try:
            j.begin("locally-abandoned", "maker", "X-Y", "maker", "buy", D(2), D(10), 1200)
            j.finish("locally-abandoned", "rejected")
        finally:
            j.close()
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS live_unsent (client_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO live_unsent VALUES ('locally-abandoned')")

    def test_local_proof_excludes_only_unsent_order_and_remote_report_contradicts_it(self):
        self.prepare_abandoned_intent()
        result = self.check()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["counts"]["local_unsent"], 1)
        self.assertEqual(result["counts"]["journal_orders"], 1)
        unexpected = self.rows[0] | {"11": "locally-abandoned", "37": "NONE", "17": "reject-abandoned",
                                     "150": "8", "39": "8", "151": "0"}
        self.assertIn("fix_report_for_local_unsent_order", self.check([*self.rows, unexpected])["errors"])

    def test_legacy_db_requires_remote_evidence_even_for_rejected_intent(self):
        self.prepare_abandoned_intent()
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("DROP TABLE live_unsent")
        result = self.check()
        self.assertEqual(result["errors"].get("missing_fix_orders"), 1)
        self.assertEqual(result["counts"]["local_unsent"], 0)

    def test_unsent_marker_conflicting_with_order_identity_or_ledger_fill_fails(self):
        self.prepare_abandoned_intent()
        with closing(sqlite3.connect(self.journal)) as db:
            db.execute("UPDATE live_orders SET exchange_id='observed-at-venue' WHERE client_id='locally-abandoned'")
            db.commit()
            self.assertIn("invalid_local_unsent_proof", self.check()["errors"])
            db.execute("UPDATE live_orders SET exchange_id=NULL WHERE client_id='locally-abandoned'")
            db.execute("UPDATE live_matches SET client_id='locally-abandoned' WHERE trade_id='fill-private'")
            db.commit()
            self.assertIn("invalid_local_unsent_proof", self.check()["errors"])
