"""Read the committed risk and P&L snapshot from an existing SQLite ledger."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from decimal import Decimal, InvalidOperation

from .ledger import Ledger, reconcile_snapshot


def _decimal(text: str) -> Decimal:
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("expected a decimal number") from exc
    if not number.is_finite():
        raise argparse.ArgumentTypeError("expected a finite number")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="existing ledger database")
    parser.add_argument("--symbol", required=True, help="instrument identifier as booked")
    parser.add_argument("--mark", required=True, type=_decimal, help="quote currency per base unit")
    parser.add_argument("--expected-maker", type=_decimal, help="external maker position in base units")
    parser.add_argument("--expected-hedge", type=_decimal, help="external hedge position in base units")
    parser.add_argument("--expected-cash", type=_decimal, help="external change in trading cash, in quote currency")
    parser.add_argument("--tolerance", type=_decimal, default=Decimal(0), help="absolute tolerance in base units")
    parser.add_argument("--cash-tolerance", type=_decimal, default=Decimal(0), help="absolute tolerance in quote currency")
    args = parser.parse_args(argv)
    reconcile = args.expected_maker is not None
    if reconcile != (args.expected_hedge is not None):
        parser.error("supply both --expected-maker and --expected-hedge")
    if not reconcile and (args.expected_cash is not None or args.tolerance or args.cash_tolerance):
        parser.error("reconciliation requires external maker and hedge positions")
    if args.cash_tolerance and args.expected_cash is None:
        parser.error("--cash-tolerance requires --expected-cash")

    try:
        with Ledger(args.db, read_only=True) as ledger:
            snapshot = ledger.snapshot(args.symbol, args.mark, require_activity=True)
        check = reconcile_snapshot(
            snapshot, args.expected_maker, args.expected_hedge, args.tolerance,
            expected_cash=args.expected_cash, cash_tolerance=args.cash_tolerance,
        ) if reconcile else None
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps({
        "snapshot": asdict(snapshot),
        "reconciliation": asdict(check) if check is not None else None,
    }, default=str))
    return 1 if check is not None and not check.ok else 0


if __name__ == "__main__":
    raise SystemExit(main())
