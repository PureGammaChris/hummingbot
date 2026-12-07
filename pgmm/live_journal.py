"""Persistent, single-owner execution journal for dedicated spot accounts."""

import fcntl
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path

from .ledger import DuplicateEventError, Fill, Ledger, Snapshot, _label, _number, _text, _timestamp


@dataclass(frozen=True)
class LiveOrder:
    client_id: str
    venue: str
    symbol: str
    role: str
    side: str
    quantity: Decimal
    price: Decimal
    created_ms: int
    filled_quantity: Decimal
    status: str
    exchange_id: str | None

    @property
    def remaining(self) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = 96
            return self.quantity - self.filled_quantity


class LiveJournal:
    """Persist intent before sending once. An unresolved intent needs venue reconciliation.

    gross_quantity tracks the venue's matched order size. Fill.quantity tracks the
    actual inventory delta after any base-denominated fees. Fill.fee is its quote
    equivalent. Matching progress and inventory/cash posting commit together.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._dispatchable: set[str] = set()
        path = Path(db_path).resolve()
        self._lease = open(path.with_name(path.name + ".lock"), "a+b")
        try:
            fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lease.close()
            raise RuntimeError("live journal already owned by another strategy process") from exc
        try:
            self._ledger = Ledger(path)
            self._db = self._ledger._db
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS live_orders (
                    client_id TEXT PRIMARY KEY, venue TEXT NOT NULL, symbol TEXT NOT NULL,
                    role TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL,
                    created_ms INTEGER NOT NULL, filled_quantity TEXT NOT NULL, status TEXT NOT NULL,
                    exchange_id TEXT, UNIQUE(venue, symbol, exchange_id)
                );
                CREATE TABLE IF NOT EXISTS live_matches (
                    venue TEXT NOT NULL, symbol TEXT NOT NULL, trade_id TEXT NOT NULL,
                    client_id TEXT NOT NULL, gross_quantity TEXT NOT NULL,
                    PRIMARY KEY (venue, symbol, trade_id)
                );
                CREATE TABLE IF NOT EXISTS live_recoveries (
                    reference TEXT PRIMARY KEY, sha256 TEXT NOT NULL, cutoff_ms INTEGER NOT NULL,
                    prior_reason TEXT NOT NULL, statement TEXT NOT NULL, applied_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_execution_times (
                    venue TEXT NOT NULL, symbol TEXT NOT NULL, trade_id TEXT NOT NULL,
                    timestamp_ms INTEGER NOT NULL, PRIMARY KEY (venue,symbol,trade_id)
                );
                CREATE TABLE IF NOT EXISTS live_audit_baselines (
                    reference TEXT PRIMARY KEY, cutoff_ms INTEGER NOT NULL, fill_rowid INTEGER NOT NULL,
                    scope_verified INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS live_unsent (
                    client_id TEXT PRIMARY KEY
                );
                CREATE INDEX IF NOT EXISTS live_matches_by_order ON live_matches(client_id);
                CREATE TABLE IF NOT EXISTS live_order_confirmations (
                    client_id TEXT PRIMARY KEY, statement_reference TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_recovery_cutoff (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), cutoff_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_start_grant (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), statement_reference TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_halt (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), reason TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(live_audit_baselines)")}
            if "scope_verified" not in columns:
                # Older checkpoints only checked the requested pair but advanced a
                # global fill cursor. Preserve history until a fresh reconciliation
                # verifies every included execution belongs to these live accounts.
                self._db.execute("ALTER TABLE live_audit_baselines ADD COLUMN scope_verified INTEGER NOT NULL DEFAULT 0")
        except BaseException:
            self._lease.close()
            raise

    def close(self) -> None:
        try:
            self._ledger.close()
        finally:
            self._lease.close()

    def snapshot(self, symbol: str, mark: Decimal) -> Snapshot:
        return self._ledger.snapshot(symbol, mark)

    def fill_mid(self, venue: str, symbol: str, trade_id: str) -> Decimal | None:
        return self._ledger.fill_mid(venue, symbol, trade_id)

    def fill_timestamp_ms(self, venue: str, symbol: str, trade_id: str) -> int | None:
        """Return the originally booked receipt time, including legacy callback times."""
        row = self._db.execute(
            "SELECT timestamp_ms FROM fills WHERE venue=? AND symbol=? AND trade_id=?", (venue, symbol, trade_id)
        ).fetchone()
        return row[0] if row else None

    def native_execution_ms(self, venue: str, symbol: str, trade_id: str) -> int | None:
        row = self._db.execute(
            "SELECT timestamp_ms FROM live_execution_times WHERE venue=? AND symbol=? AND trade_id=?",
            (venue, symbol, trade_id),
        ).fetchone()
        return row[0] if row else None

    def _has_history(self) -> bool:
        row = self._db.execute("""
            SELECT EXISTS(SELECT 1 FROM live_orders) OR EXISTS(SELECT 1 FROM fills)
                OR EXISTS(SELECT 1 FROM cash_events) OR EXISTS(SELECT 1 FROM ledger_totals)
                OR EXISTS(SELECT 1 FROM live_recoveries)
        """).fetchone()
        return bool(row[0])

    def authorize_start(self, *, now_ms: int | None = None, max_age_ms: int | None = None) -> bool:
        """Consume a grant once. Live callers provide UTC milliseconds and their maximum snapshot age."""
        if (now_ms is None) != (max_age_ms is None):
            raise ValueError("supply both now_ms and max_age_ms")
        if now_ms is not None:
            _timestamp(now_ms)
            if type(max_age_ms) is not int or max_age_ms <= 0:
                raise ValueError("max_age_ms must be a positive integer")
        with self._ledger._writer():
            if self.halt_reason() or self.active_orders() or self._unverified_orders():
                return False
            grant = self._db.execute("""
                SELECT r.cutoff_ms FROM live_start_grant AS g
                JOIN live_recoveries AS r ON r.reference = g.statement_reference
                JOIN live_audit_baselines AS b ON b.reference=r.reference AND b.scope_verified=1
                WHERE g.singleton=1
            """).fetchone()
            self._invalidate_start_grant()
            if grant is None:
                return not self._has_history()
            return now_ms is None or 0 <= now_ms - grant[0] <= max_age_ms

    def _unverified_orders(self) -> set[str]:
        # Pre-migration history has no confirmations and is reconciled on its next start.
        rows = self._db.execute("""
            SELECT client_id FROM live_orders EXCEPT SELECT client_id FROM live_order_confirmations
            EXCEPT
            SELECT u.client_id FROM live_unsent AS u JOIN live_orders AS o USING(client_id)
            WHERE o.status='rejected' AND o.exchange_id IS NULL AND o.filled_quantity='0'
              AND NOT EXISTS(SELECT 1 FROM live_matches AS m WHERE m.client_id=u.client_id)
        """)
        return {r[0] for r in rows}

    def _invalidate_start_grant(self, changed_order: str | None = None) -> None:
        self._db.execute("DELETE FROM live_start_grant")
        if changed_order is not None:
            self._db.execute("DELETE FROM live_order_confirmations WHERE client_id=?", (changed_order,))

    def halt(self, reason: str) -> None:
        with self._ledger._writer():
            self._invalidate_start_grant()
            self._db.execute("INSERT OR IGNORE INTO live_halt VALUES (1, ?)", (_label(reason, "reason"),))

    def halt_reason(self) -> str | None:
        row = self._db.execute("SELECT reason FROM live_halt WHERE singleton=1").fetchone()
        return row[0] if row else None

    @staticmethod
    def _order(row: tuple) -> LiveOrder:
        return LiveOrder(*row[:5], Decimal(row[5]), Decimal(row[6]), row[7], Decimal(row[8]), *row[9:])

    def get_order(self, client_id: str) -> LiveOrder | None:
        row = self._db.execute("SELECT * FROM live_orders WHERE client_id=?", (client_id,)).fetchone()
        return self._order(row) if row else None

    def _require_order(self, client_id: str) -> LiveOrder:
        order = self.get_order(client_id)
        if order is None:
            raise ValueError(f"unknown client order {client_id}")
        return order

    def active_orders(self, symbol: str | None = None) -> list[LiveOrder]:
        sql = "SELECT * FROM live_orders WHERE status IN ('pending','open')"
        args = ()
        if symbol is not None:
            sql += " AND symbol=?"
            args = (symbol,)
        return [self._order(row) for row in self._db.execute(sql + " ORDER BY rowid", args)]

    def begin(self, client_id: str, venue: str, symbol: str, role: str, side: str,
              quantity: Decimal, price: Decimal, created_ms: int = 0) -> bool:
        """True authorizes one initial send. False means the client ID is already journaled."""
        for name, value in (("client_id", client_id), ("venue", venue), ("symbol", symbol)):
            _label(value, name)
        if role not in ("maker", "hedge") or side not in ("buy", "sell"):
            raise ValueError("invalid order role or side")
        quantity = _number(quantity, "quantity")
        price = _number(price, "price")
        if min(price, quantity) <= 0 or _timestamp(created_ms) is None:
            raise ValueError("invalid order price, quantity or timestamp")
        fields = (client_id, venue, symbol, role, side, _text(quantity), _text(price), created_ms)
        with self._ledger._writer():
            if self.halt_reason():
                raise RuntimeError("live submission is halted")
            prior = self._db.execute(
                "SELECT client_id,venue,symbol,role,side,quantity,price,created_ms FROM live_orders WHERE client_id=?",
                (client_id,),
            ).fetchone()
            if prior:
                if prior != fields:
                    raise DuplicateEventError(f"conflicting order intent {client_id}")
                return False
            self._invalidate_start_grant(client_id)
            self._db.execute("INSERT INTO live_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, '0', 'pending', NULL)", fields)
        self._dispatchable.add(client_id)
        return True

    def claim_send(self, client_id: str) -> None:
        """Call immediately before connector handoff. A crash after claim stays unresolved."""
        order = self._require_order(client_id)
        if client_id not in self._dispatchable or order.status != "pending" or self.halt_reason():
            raise ValueError("order has no active dispatch right")
        self._dispatchable.remove(client_id)

    def _is_unsent(self, client_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM live_unsent WHERE client_id=?", (client_id,)).fetchone() is not None

    def abandon_unsent(self, client_id: str) -> None:
        """Close only this instance's intent that never crossed the connector boundary."""
        with self._ledger._writer():
            order = self._require_order(client_id)
            has_match = self._db.execute("SELECT 1 FROM live_matches WHERE client_id=? LIMIT 1", (client_id,)).fetchone()
            if order.exchange_id is not None or order.filled_quantity or has_match:
                raise ValueError("venue activity prevents local abandonment")
            if self._is_unsent(client_id) and order.status == "rejected":
                return
            if client_id not in self._dispatchable or order.status != "pending":
                raise ValueError("cannot prove this intent was never handed to the connector")
            self._invalidate_start_grant(client_id)
            self._db.execute("INSERT INTO live_unsent VALUES (?)", (client_id,))
            self._db.execute("UPDATE live_orders SET status='rejected' WHERE client_id=?", (client_id,))
        self._dispatchable.remove(client_id)

    def accept(self, client_id: str, exchange_id: str) -> None:
        _label(exchange_id, "exchange_id")
        with self._ledger._writer():
            order = self._require_order(client_id)
            if order.exchange_id not in (None, exchange_id):
                raise DuplicateEventError(f"conflicting exchange order ID for {client_id}")
            if order.status == "rejected":
                raise ValueError("rejected order received an acknowledgement")
            status = "open" if order.status == "pending" else order.status
            if status != order.status or exchange_id != order.exchange_id:
                self._invalidate_start_grant(client_id)
            self._db.execute("UPDATE live_orders SET exchange_id=?,status=? WHERE client_id=?",
                             (exchange_id, status, client_id))

    def record_fill(self, client_id: str, fill: Fill, gross_quantity: Decimal | None = None, *,
                    execution_time_ms: int | None = None) -> bool:
        gross = _number(fill.quantity if gross_quantity is None else gross_quantity, "gross quantity")
        if gross <= 0:
            raise ValueError("gross fill quantity must be positive")
        with self._ledger._writer():
            order = self._require_order(client_id)
            if (fill.venue, fill.symbol, fill.side, fill.role) != (order.venue, order.symbol, order.side, order.role):
                raise ValueError("execution does not match journaled order")
            key = (fill.venue, fill.symbol, fill.trade_id)
            prior = self._db.execute(
                "SELECT client_id,gross_quantity FROM live_matches WHERE venue=? AND symbol=? AND trade_id=?", key
            ).fetchone()
            if prior and prior != (client_id, _text(gross)):
                raise DuplicateEventError(f"conflicting order or gross quantity for execution {key}")
            booked = self._ledger._record_fill_in_transaction(fill)
            if booked == bool(prior):
                raise RuntimeError("ledger execution and order journal disagree")
            if execution_time_ms is not None:
                _timestamp(execution_time_ms)
                attested = self.native_execution_ms(*key)
                if attested is not None and attested != execution_time_ms:
                    raise DuplicateEventError(f"conflicting exchange execution timestamp for {key}")
                if prior and attested is None:
                    earliest = self._db.execute("""
                        SELECT MIN(b.cutoff_ms) FROM fills f JOIN live_audit_baselines b ON f.rowid<=b.fill_rowid
                        WHERE f.venue=? AND f.symbol=? AND f.trade_id=?
                    """, key).fetchone()[0]
                    if earliest is not None and execution_time_ms > earliest:
                        raise ValueError("new execution time contradicts independent account baseline")
                self._db.execute("INSERT OR IGNORE INTO live_execution_times VALUES (?,?,?,?)",
                                 (*key, execution_time_ms))
            if prior:
                return False
            cumulative = order.filled_quantity + gross
            if cumulative > order.quantity:
                raise ValueError("venue gross fills exceed the original order")
            if order.status == "rejected":
                raise ValueError("execution received after definitive rejection")
            self._invalidate_start_grant(client_id)
            self._db.execute("INSERT INTO live_matches VALUES (?, ?, ?, ?, ?)", (*key, client_id, _text(gross)))
            status = "filled" if cumulative == order.quantity else order.status
            if status == "pending":
                status = "open"
            self._db.execute("UPDATE live_orders SET filled_quantity=?, status=? WHERE client_id=?",
                             (_text(cumulative), status, client_id))
        return True

    def finish(self, client_id: str, status: str) -> None:
        """Only an authoritative venue event can close a pending or open intent."""
        if status not in ("filled", "cancelled", "rejected"):
            raise ValueError("unsupported terminal order state")
        with self._ledger._writer():
            order = self._require_order(client_id)
            if self._is_unsent(client_id):
                raise ValueError("external order report conflicts with a locally abandoned intent")
            if order.status == status:
                return
            if order.status not in ("open", "pending"):
                raise ValueError(f"conflicting terminal status for {client_id}")
            if status == "filled" and order.filled_quantity != order.quantity:
                raise ValueError("completion precedes all matching receipts")
            if status == "rejected" and order.filled_quantity:
                raise ValueError("partially filled order cannot be rejected")
            self._invalidate_start_grant(client_id)
            self._db.execute("UPDATE live_orders SET status=? WHERE client_id=?", (status, client_id))
