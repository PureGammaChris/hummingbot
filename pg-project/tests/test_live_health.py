import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from pgmm.live_health import LiveHealth, main, read_health


class LiveHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "worker.health.json"
        self.health = LiveHealth(self.path)

    def publish(self, **changes):
        defaults = dict(maker_ready=True, hedge_ready=True, maker_stale=False, hedge_stale=False,
                        pending_orders=1, net_exposure=Decimal("-0.02"), halt_reason=None)
        self.health.publish(**(defaults | changes))

    def test_lifecycle_and_health(self):
        self.assertEqual(read_health(self.path)["state"], "starting")
        self.publish()
        current = read_health(self.path)
        self.assertEqual((current["state"], current["pending_orders"], current["net_exposure"]),
                         ("healthy", 1, "-0.02"))
        self.health.close()
        self.assertEqual(read_health(self.path)["state"], "stopped")

    def test_every_operational_fault_returns_nonzero(self):
        for changes, expected in [
            ({"enabled": False}, "disabled"), ({"hedge_stale": True}, "book_stale"),
            ({"maker_ready": False}, "connector_unready"), ({"draining": True}, "draining"),
            ({"net_exposure": None}, "unreconciled"), ({"halt_reason": "operator stop file"}, "halted"),
        ]:
            with self.subTest(expected=expected):
                self.publish(**changes)
                with redirect_stdout(io.StringIO()) as stream:
                    self.assertEqual(main([str(self.path)]), 1)
                self.assertEqual(json.loads(stream.getvalue())["state"], expected)

    def test_external_watcher_detects_worker_death_and_bad_clocks(self):
        with patch("pgmm.live_health._now_ms", return_value=1000):
            self.publish()
        self.assertEqual(read_health(self.path, 100, now_ms=1100)["state"], "healthy")
        self.assertEqual(read_health(self.path, 100, now_ms=1101)["state"], "heartbeat_expired")
        self.assertEqual(read_health(self.path, 100, now_ms=999)["state"], "clock_mismatch")

    def test_untrusted_snapshot_and_private_exception_fail_closed(self):
        self.publish(halt_reason="tick failure: customer-secret-token")
        self.assertNotIn("customer-secret", self.path.read_text())
        self.assertEqual(read_health(self.path)["halt_reason"], "tick_failure")
        raw = json.loads(self.path.read_text())
        raw["maker_ready"] = 1
        self.path.write_text(json.dumps(raw))
        self.assertEqual(read_health(self.path)["state"], "invalid_snapshot")
        self.path.unlink()
        self.assertEqual(read_health(self.path)["state"], "unavailable")

    def test_drain_is_read_only_and_per_worker(self):
        self.assertFalse(self.health.drain_requested)
        self.health.drain_path.touch()
        self.assertTrue(self.health.drain_requested)
        self.assertFalse(LiveHealth(self.path.with_name("other.json")).drain_requested)
        self.assertTrue(self.health.drain_path.exists())

    def test_external_audit_watch_expires_before_heartbeat(self):
        with patch("pgmm.live_health._now_ms", return_value=1900):
            self.publish(account_audit="matched", audit_cutoff_ms=1000, audit_valid_until_ms=2000,
                         hedge_tier="partial")
        active = read_health(self.path, now_ms=2000)
        self.assertEqual((active["state"], active["hedge_tier"]), ("healthy", "partial"))
        self.assertEqual(read_health(self.path, now_ms=2001)["state"], "account_audit_expired")

    def test_matched_statement_ahead_of_probe_clock_is_unhealthy(self):
        with patch("pgmm.live_health._now_ms", return_value=1000):
            self.publish(account_audit="matched", audit_cutoff_ms=1100, audit_valid_until_ms=1500)
        self.assertEqual(read_health(self.path, now_ms=1001)["state"], "clock_mismatch")

    def test_unavailable_or_inconsistent_evidence_is_unhealthy(self):
        for status in ("waiting", "mismatch"):
            self.publish(account_audit=status)
            self.assertEqual(read_health(self.path)["state"], "account_audit_" + status)
        with self.assertRaises(ValueError):
            self.publish(account_audit="matched", audit_cutoff_ms=3000, audit_valid_until_ms=2000)
        self.publish(account_audit="mismatch", halt_reason="account audit private account id")
        self.assertEqual(read_health(self.path)["halt_reason"], "account_audit")
        self.assertNotIn("private account", self.path.read_text())

    def test_concurrent_reader_sees_only_complete_snapshots(self):
        self.publish()
        results = []
        def observer():
            for _ in range(150):
                results.append(read_health(self.path)["state"])
        thread = threading.Thread(target=observer)
        thread.start()
        for i in range(20):
            self.publish(pending_orders=i)
        thread.join()
        self.assertEqual(set(results), {"healthy"})
