"""Import normalized private gateway statements with the live strategy stopped."""

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .ledger import Fill, _label, _timestamp
from .live_journal import LiveJournal


def _amount(row: dict, name: str) -> Decimal:
    raw = row[name]
    if not isinstance(raw, str):
        raise ValueError(f"{name} requires an exact decimal string")
    value = Decimal(raw)
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _rows(statement: dict, key: str) -> list:
    rows = statement[key]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{key} must be an array of records")
    return rows


def recover(journal: LiveJournal, statement: dict, *, apply: bool = False) -> dict:
    """Replay and verify the complete statement atomically. Dry runs roll back all writes."""
    reference = _label(statement["reference"], "reference")
    _label(statement["source"], "source")
    symbol = _label(statement["symbol"], "symbol")
    cutoff = _timestamp(statement["cutoff_ms"])
    if cutoff is None:
        raise ValueError("cutoff_ms is required")
    mark = _amount(statement, "mark")
    accounts = {}
    expected_cash = {}
    expected_base = {}
    for row in _rows(statement, "accounts"):
        role = row["role"]
        if role not in ("maker", "hedge") or role in accounts:
            raise ValueError("expected one maker and one hedge account")
        accounts[role] = (_label(row["venue"], "venue"), _label(row["subaccount"], "subaccount"))
        if row["open_client_ids"] != []:
            raise ValueError("both venue snapshots must confirm no open orders")
        expected_base[role] = _amount(row, "base_delta")
        expected_cash[role] = _amount(row, "quote_cash_delta")
    if set(accounts) != {"maker", "hedge"} or accounts["maker"][0] == accounts["hedge"][0]:
        raise ValueError("both dedicated venue accounts are required")
    canonical = json.dumps(statement, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    db = journal._db

    class DryRun(Exception):
        pass

    try:
        with journal._ledger._writer():
            reason = journal.halt_reason()
            unresolved = {o.client_id for o in journal.active_orders()}
            if not reason and not unresolved and not journal._has_history():
                raise ValueError("journal is pristine; no prior trading session to reconcile")
            if db.execute("SELECT 1 FROM live_recoveries WHERE reference=?", (reference,)).fetchone():
                raise ValueError("statement reference already applied")
            last = db.execute("SELECT cutoff_ms,statement FROM live_recoveries ORDER BY cutoff_ms DESC LIMIT 1").fetchone()
            if last:
                previous_accounts = {r["role"]: (r["venue"], r["subaccount"]) for r in json.loads(last[1])["accounts"]}
                if cutoff <= last[0] or accounts != previous_accounts:
                    raise ValueError("stale cutoff or changed dedicated account identity")
            for venue, pair, role, created in db.execute("SELECT DISTINCT venue,symbol,role,created_ms FROM live_orders"):
                if pair != symbol or accounts[role][0] != venue or created > cutoff:
                    raise ValueError("statement scope or cutoff differs from the journal")
            latest_fill = db.execute("SELECT MAX(timestamp_ms) FROM fills").fetchone()[0]
            if latest_fill is not None and latest_fill > cutoff:
                raise ValueError("statement precedes an existing receipt")

            touched = set()
            for row in _rows(statement, "fills"):
                order = journal._require_order(row["client_id"])
                if row["event_type"] != "trade":
                    raise ValueError("corrections and busts require separate accounting review")
                if (row["venue"], row["subaccount"]) != accounts[order.role]:
                    raise ValueError("execution account mismatch")
                timestamp = _timestamp(row["timestamp_ms"])
                if timestamp is None or not order.created_ms <= timestamp <= cutoff:
                    raise ValueError("receipt timestamp outside order/cutoff interval")
                gross = _amount(row, "last_qty")
                price = _amount(row, "last_px")
                base_fee, quote_fee = _amount(row, "base_fee"), _amount(row, "quote_fee")
                quantity = gross - base_fee if order.side == "buy" else gross + base_fee
                exec_id = _label(row["exec_id"], "exec_id")
                mid = journal.fill_mid(order.venue, symbol, exec_id)
                if mid is None:
                    mid = _amount(row, "reference_mid")
                fill = Fill(order.venue, exec_id, symbol, order.role, row["side"], quantity, price,
                            mid, quote_fee + base_fee * price, timestamp)
                journal.record_fill(order.client_id, fill, gross_quantity=gross)
                touched.add(order.client_id)

            confirmed = set()
            for row in _rows(statement, "orders"):
                order = journal._require_order(row["client_id"])
                if order.client_id in confirmed or (row["venue"], row["subaccount"]) != accounts[order.role]:
                    raise ValueError("ambiguous terminal order record")
                confirmed.add(order.client_id)
                if _amount(row, "cum_qty") != order.filled_quantity:
                    raise ValueError(f"venue cumulative fill discrepancy for {order.client_id}")
                exchange_id = row["exchange_id"]
                if exchange_id is not None:
                    if order.status == "rejected" and order.exchange_id != exchange_id:
                        raise ValueError("exchange identity conflicts with prior rejection")
                    if order.status != "rejected":
                        journal.accept(order.client_id, exchange_id)
                elif row["status"] != "rejected" or order.exchange_id is not None:
                    raise ValueError("terminal record missing the exchange order ID")
                journal.finish(order.client_id, row["status"])
            if not (unresolved | touched).issubset(confirmed) or journal.active_orders():
                raise ValueError("missing terminal record for an unresolved or recovered order")

            cash = {"maker": Decimal(0), "hedge": Decimal(0)}
            for role, side, quantity, price, fee in db.execute(
                "SELECT role,side,quantity,price,fee FROM fills WHERE symbol=?", (symbol,)
            ):
                signed = Decimal(quantity) if side == "buy" else -Decimal(quantity)
                cash[role] -= signed * Decimal(price) + Decimal(fee)
            check = journal._ledger.reconcile(symbol, mark, expected_base["maker"], expected_base["hedge"],
                                               expected_cash=sum(expected_cash.values()))
            if not check.ok or cash != expected_cash:
                raise ValueError("independent base or quote balance deltas do not reconcile exactly")
            db.execute("INSERT INTO live_recoveries VALUES (?, ?, ?, ?, ?, ?)",
                       (reference, digest, cutoff, reason or "pre-start reconciliation", canonical,
                        datetime.now(timezone.utc).isoformat()))
            db.execute("DELETE FROM live_halt")
            db.execute("INSERT OR REPLACE INTO live_start_grant VALUES (1, ?)", (reference,))
            if not apply:
                raise DryRun()
    except DryRun:
        pass
    return {"reference": reference, "sha256": digest, "applied": apply, "cutoff_ms": cutoff,
            "maker_cash": str(cash["maker"]), "hedge_cash": str(cash["hedge"])}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="existing live strategy database")
    parser.add_argument("--statement", type=Path, required=True, help="normalized private statement JSON")
    parser.add_argument("--apply", action="store_true", help="commit reconciliation and clear the halt")
    args = parser.parse_args(argv)
    try:
        if not args.db.is_file():
            raise ValueError("live journal path must exist")
        statement = json.loads(args.statement.read_text())
        with closing(LiveJournal(args.db)) as journal:
            result = recover(journal, statement, apply=args.apply)
        print(json.dumps(result))
        return 0
    except (ValueError, TypeError, KeyError, RuntimeError, InvalidOperation, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
