import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pgmm


class CliContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.run_dir = self.directory / "session"

    def cli(self, *args, module="pgmm"):
        # Launch in a different working directory, using the same package
        # under test (checkout or installed distribution) as this process.
        env = dict(os.environ, PYTHONPATH=str(Path(pgmm.__file__).resolve().parents[1]))
        return subprocess.run(
            [sys.executable, "-m", module, *args], cwd=self.directory, env=env,
            text=True, capture_output=True, timeout=30,
        )

    def replay(self, *extra):
        return self.cli("replay", "--run-dir", self.run_dir, *extra)

    def test_packaged_default_tape_and_trace_match_summary(self):
        process = self.replay()
        self.assertEqual(process.returncode, 0, process.stderr)
        report = json.loads(process.stdout)
        saved = json.loads((self.run_dir / "summary.json").read_text())
        trace = (self.run_dir / "events.jsonl").read_text().splitlines()
        self.assertEqual(saved, report)
        self.assertEqual(len(trace), report["events"])
        self.assertEqual(report["events"], 12)
        self.assertEqual(report["counts"]["maker_fills"], 4)
        self.assertEqual(report["counts"]["hedge_fills"], 4)
        self.assertTrue(report["reconciliation"]["ok"])
        self.assertEqual(report["open_orders_at_shutdown"], 0)

    def test_existing_directory_refused_and_preserved(self):
        self.run_dir.mkdir()
        sentinel = self.run_dir / "marker"
        sentinel.write_text("previous session")
        self.assertNotEqual(self.replay().returncode, 0)
        self.assertEqual(list(self.run_dir.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "previous session")

    def test_failed_run_never_publishes_summary(self):
        tape = self.directory / "broken.jsonl"
        tape.write_text('{"type":"clock","ts":10}\n')
        process = self.replay("--tape", tape)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("no valid maker book", process.stderr)
        self.assertFalse((self.run_dir / "summary.json").exists())

    def test_monitor_reads_committed_snapshot_and_reconciles_external_positions(self):
        process = self.replay()
        self.assertEqual(process.returncode, 0, process.stderr)
        report = json.loads(process.stdout)
        snapshot = report["snapshot"]
        db = self.run_dir / "ledger.sqlite"
        before = db.read_bytes()
        query = ["--db", db, "--symbol", snapshot["symbol"], "--mark", snapshot["mark"]]
        monitor = self.cli(
            *query, "--expected-maker", snapshot["maker_position"],
            "--expected-hedge", snapshot["hedge_position"], "--expected-cash", snapshot["cash"],
            module="pgmm.monitor",
        )
        self.assertEqual(monitor.returncode, 0, monitor.stderr)
        result = json.loads(monitor.stdout)
        self.assertEqual(result["snapshot"], snapshot)
        self.assertTrue(result["reconciliation"]["ok"])
        mismatch = self.cli(*query, "--expected-maker", "200", "--expected-hedge", "0", module="pgmm.monitor")
        self.assertEqual(mismatch.returncode, 1)
        self.assertFalse(json.loads(mismatch.stdout)["reconciliation"]["ok"])
        self.assertEqual(db.read_bytes(), before)

    def test_config_cli_applies_valid_toml_rejects_typo(self):
        config = self.directory / "settings.toml"
        config.write_text('[session]\nallocated_capitl = "2000"\n')
        invalid = self.replay("--config", config)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("allocated_capitl", invalid.stderr)
        self.assertFalse((self.run_dir / "summary.json").exists())
        config.write_text('[session]\nallocated_capital = "2000"\n[quotes]\nlevels = 1\n')
        valid = self.replay("--config", config)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        report = json.loads(valid.stdout)
        self.assertEqual(report["config"]["quotes"]["levels"], 1)
        self.assertEqual(report["performance"]["allocated_capital"], "2000")
