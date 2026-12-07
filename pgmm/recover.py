"""Import normalized private gateway statements with the live strategy stopped."""

import argparse
import hashlib
import json
import sqlite3
import sys
from time import time_ns
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .ledger import Fill, _label, _timestamp, reconcile_snapshot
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


def _execution_cash(db, symbol, accounts, cutoff):
    """Validate all receipts covered by the checkpoint's global row high-water."""
    cash = {"maker": Decimal(0), "hedge": Decimal(0)}
    rows = db.execute("""
        SELECT f.role,f.side,f.quantity,f.price,f.fee,f.symbol,f.venue,
               o.role,o.side,o.symbol,o.venue,COALESCE(t.timestamp_ms,f.timestamp_ms)
        FROM fills f LEFT JOIN live_matches m USING(venue,symbol,trade_id)
        LEFT JOIN live_orders o ON o.client_id=m.client_id
        LEFT JOIN live_execution_times t ON (t.venue,t.symbol,t.trade_id)=(f.venue,f.symbol,f.trade_id)
    """)
    for role, side, qty, px, fee, pair, venue, order_role, order_side, order_pair, order_venue, ts in rows:
        if (role not in accounts or pair != symbol or accounts[role][0] != venue
                or (role, side, pair, venue) != (order_role, order_side, order_pair, order_venue)):
            raise ValueError("execution has no matching dedicated order attribution")
        if ts is not None and ts > cutoff:
            raise ValueError("statement precedes an existing receipt")
        signed = Decimal(qty) if side == "buy" else -Decimal(qty)
        cash[role] -= signed * Decimal(px) + Decimal(fee)
    if db.execute("""
        SELECT 1 FROM live_matches m LEFT JOIN fills f USING(venue,symbol,trade_id)
        WHERE f.trade_id IS NULL LIMIT 1
    """).fetchone():
        raise ValueError("order match missing its execution receipt")
    return cash


def recover(journal: LiveJournal, statement: dict, *, apply: bool = False) -> dict:
    """Replay and verify the complete statement atomically. Dry runs roll back all writes."""
    # An attempted commitment supersedes any unused earlier permission. Commit
    # the revocation first so validation failure or process death fails closed.
    # LiveJournal owns the exclusive strategy lease throughout both transactions.
    if apply:
        with journal._ledger._writer():
            journal._invalidate_start_grant()
    if not isinstance(statement, dict):
        raise ValueError("statement must be a JSON object")
    reference = _label(statement["reference"], "reference")
    _label(statement["source"], "source")
    symbol = _label(statement["symbol"], "symbol")
    cutoff = _timestamp(statement["cutoff_ms"])
    if cutoff is None or cutoff > time_ns() // 1_000_000:
        raise ValueError("cutoff_ms must be a completed UTC snapshot")
    mark = _amount(statement, "mark")
    accounts = {}
    account_rows = _rows(statement, "accounts")
    for row in account_rows:
        role = row["role"]
        if role not in ("maker", "hedge") or role in accounts:
            raise ValueError("expected one maker and one hedge account")
        accounts[role] = (_label(row["venue"], "venue"), _label(row["subaccount"], "subaccount"))
    if set(accounts) != {"maker", "hedge"} or accounts["maker"][0] == accounts["hedge"][0]:
        raise ValueError("both dedicated venue accounts are required")
    canonical = json.dumps(statement, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    db = journal._db

    # Remember the latest submitted account snapshot even when it reveals a
    # mismatch. A report from before that evidence cannot subsequently unlock.
    last = db.execute("SELECT cutoff_ms,statement FROM live_recoveries ORDER BY cutoff_ms DESC LIMIT 1").fetchone()
    if last:
        previous = json.loads(last[1])
        prior_accounts = {r["role"]: (r["venue"], r["subaccount"]) for r in previous["accounts"]}
        if accounts != prior_accounts or previous["symbol"] != symbol:
            raise ValueError("changed dedicated account identity or symbol")
    for venue, pair, role in db.execute("SELECT DISTINCT venue,symbol,role FROM live_orders"):
        if pair != symbol or accounts[role][0] != venue:
            raise ValueError("statement scope differs from the journal")
    with journal._ledger._writer():
        latest = db.execute("SELECT cutoff_ms FROM live_recovery_cutoff WHERE singleton=1").fetchone()
        if latest and cutoff < latest[0]:
            raise ValueError("stale cutoff predates a more recent submitted statement")
        if apply:
            db.execute("INSERT OR REPLACE INTO live_recovery_cutoff VALUES (1, ?)", (cutoff,))

    expected_cash = {}
    expected_base = {}
    for row in account_rows:
        # Older recovery exports use the top-level common cutoff only.
        account_cutoff = row.get("cutoff_ms", cutoff)
        if type(account_cutoff) is not int or account_cutoff != cutoff:
            raise ValueError("account cutoffs differ")
        if row.get("unconverted_fees", []) != []:
            raise ValueError("account statement contains unconverted or unknown fees")
        if row["open_client_ids"] != []:
            raise ValueError("both venue snapshots must confirm no open orders")
        expected_base[row["role"]] = _amount(row, "base_delta")
        expected_cash[row["role"]] = _amount(row, "quote_cash_delta")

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
            if last and cutoff <= last[0]:
                raise ValueError("stale cutoff does not advance the last confirmed statement")
            latest_creation = db.execute("SELECT MAX(created_ms) FROM live_orders").fetchone()[0]
            if latest_creation is not None and cutoff < latest_creation:
                raise ValueError("statement precedes a known order")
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
                original = journal.fill_timestamp_ms(order.venue, symbol, exec_id)
                fill = Fill(order.venue, exec_id, symbol, order.role, row["side"], quantity, price,
                            mid, quote_fee + base_fee * price, timestamp if original is None else original)
                journal.record_fill(order.client_id, fill, gross_quantity=gross, execution_time_ms=timestamp)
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
            if not (journal._unverified_orders() | unresolved | touched).issubset(confirmed) or journal.active_orders():
                raise ValueError("missing independent terminal record for a new, changed or unresolved order")
            db.executemany(
                "INSERT OR REPLACE INTO live_order_confirmations VALUES (?, ?)",
                ((client_id, reference) for client_id in confirmed),
            )

            cash = _execution_cash(db, symbol, accounts, cutoff)
            snapshot = journal.snapshot(symbol, mark)
            # Venue trading cash deltas exclude all separately posted non-trade income and costs.
            nontrade_cash = snapshot.funding + snapshot.service_income - snapshot.borrowing - snapshot.operating
            check = reconcile_snapshot(snapshot, expected_base["maker"], expected_base["hedge"],
                                       expected_cash=sum(expected_cash.values()) + nontrade_cash)
            if not check.ok or cash != expected_cash:
                raise ValueError("independent base or quote balance deltas do not reconcile exactly")
            db.execute("INSERT INTO live_recoveries VALUES (?, ?, ?, ?, ?, ?)",
                       (reference, digest, cutoff, reason or "pre-start reconciliation", canonical,
                        datetime.now(timezone.utc).isoformat()))
            highwater = db.execute("SELECT COALESCE(MAX(rowid),0) FROM fills").fetchone()[0]
            db.execute("""INSERT INTO live_audit_baselines (reference,cutoff_ms,fill_rowid,scope_verified)
                          VALUES (?,?,?,1)""", (reference, cutoff, highwater))
            db.execute("DELETE FROM live_halt")
            db.execute("INSERT OR REPLACE INTO live_start_grant VALUES (1, ?)", (reference,))
            if not apply:
                raise DryRun()
    except DryRun:
        pass
    return {"reference": reference, "sha256": digest, "applied": apply, "cutoff_ms": cutoff,
            "maker_cash": str(cash["maker"]), "hedge_cash": str(cash["hedge"])}


def _unique_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate statement field {key}")
        result[key] = value
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="existing live strategy database")
    parser.add_argument("--statement", type=Path, required=True, help="normalized private statement JSON")
    parser.add_argument("--apply", action="store_true", help="commit reconciliation and clear the halt")
    args = parser.parse_args(argv)
    try:
        if not args.db.is_file():
            raise ValueError("live journal path must exist")
        raw = args.statement.read_text()
        with closing(LiveJournal(args.db)) as journal:
            try:
                statement = json.loads(raw, object_pairs_hook=_unique_keys)
            except ValueError:
                if args.apply:
                    with journal._ledger._writer():
                        journal._invalidate_start_grant()
                raise
            result = recover(journal, statement, apply=args.apply)
        print(json.dumps(result))
        return 0
    except (ValueError, TypeError, KeyError, RuntimeError, ArithmeticError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
