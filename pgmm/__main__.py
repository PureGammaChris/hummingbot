"""Run a deterministic paper session from a JSONL tape."""

import argparse
import hashlib
import io
import json
import sqlite3
import sys
from dataclasses import asdict
from decimal import DecimalException
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from .replay import ReplayConfig, replay
from .tape import load_tape


def run(args, directory):
    config = ReplayConfig()
    if args.config:
        from .config import load_config
        config = load_config(args.config)
    tape = (args.tape or files("pgmm").joinpath("data", "demo.jsonl")).read_bytes()
    events = load_tape(io.StringIO(tape.decode("utf-8")))
    directory.mkdir(parents=True, exist_ok=False)
    with (directory / "events.jsonl").open("w", encoding="utf-8") as stream:
        def emit(event):
            print(json.dumps(event, default=str), file=stream, flush=True)

        summary = replay(events, directory, config, emit)
    summary["input_sha256"] = hashlib.sha256(tape).hexdigest()
    summary["config"] = asdict(config)
    report = json.dumps(summary, default=str, ensure_ascii=False, indent=2)
    pending = directory / ".summary.tmp"
    pending.write_text(report + "\n", encoding="utf-8")
    pending.rename(directory / "summary.json")
    print(report)


def main(argv=None):
    cli = argparse.ArgumentParser(prog="python -m pgmm", description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    paper = sub.add_parser("replay", help="replay an event tape, starting flat")
    paper.add_argument("--tape", type=Path, help="custom JSONL tape (default: packaged demo)")
    paper.add_argument("--config", type=Path, help="TOML strategy and risk settings")
    paper.add_argument("--run-dir", type=Path, help="new directory for orders, ledger, trace and summary")
    args = cli.parse_args(argv)
    try:
        if args.run_dir:
            run(args, args.run_dir)
        else:
            with TemporaryDirectory(prefix="pgmm-") as tmp:
                run(args, Path(tmp) / "session")
    except (OSError, ValueError, sqlite3.Error, DecimalException, RuntimeError) as exc:
        cli.exit(1, f"replay failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
