"""Single-account spot-equivalent execution journal. All cash is in the symbol's quote currency.

Start each symbol flat and measure cash as trading cash flow since inception. Maker
and hedge fills must refer to the same base unit. Convert fees and linear hedge
contracts into these units before booking. Use one Ledger connection per thread.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path

ZERO = Decimal(0)


def _number(
    value: Decimal, label: str, *, integer_places: int = 18, fractional_places: int = 18
) -> Decimal:
    if not isinstance(value, (Decimal, int)) or isinstance(value, bool):
        raise ValueError(f"{label} requires a Decimal or integer")
    value = Decimal(value)
    if not value.is_finite():
        raise ValueError(f"{label} must be finite")
    if not value:
        return ZERO
    parts = value.as_tuple()
    # Canonicalize insignificant trailing zeros without context rounding.
    end = len(parts.digits)
    while end > 1 and parts.digits[end - 1] == 0:
        end -= 1
    exponent = parts.exponent + len(parts.digits) - end
    if value.adjusted() >= integer_places or exponent < -fractional_places:
        raise ValueError(f"{label} exceeds ledger precision")
    return Decimal((parts.sign, parts.digits[:end], exponent))


def _text(value: Decimal) -> str:
    raw = format(value, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


def _label(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty identifier without surrounding space")
    return value


def _timestamp(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value < 2**63):
        raise ValueError("timestamp_ms must be a nonnegative integer")
    return value


@dataclass(frozen=True)
class Fill:
    venue: str
    trade_id: str
    symbol: str
    role: str
    side: str
    quantity: Decimal
    price: Decimal
    mid: Decimal
    fee: Decimal = ZERO  # Positive cost, negative rebate
    timestamp_ms: int | None = None


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    mark: Decimal
    maker_position: Decimal
    hedge_position: Decimal
    net_position: Decimal
    maker_spread: Decimal
    hedge_execution: Decimal
    maker_inventory_pnl: Decimal
    hedge_inventory_pnl: Decimal
    inventory_pnl: Decimal
    fees: Decimal
    funding: Decimal
    borrowing: Decimal
    operating: Decimal
    service_income: Decimal
    cash: Decimal
    net_pnl: Decimal


@dataclass(frozen=True)
class Reconciliation:
    ok: bool
    maker_difference: Decimal
    hedge_difference: Decimal
    cash_difference: Decimal | None


class DuplicateEventError(ValueError):
    """An existing exchange execution or cash reference has a different payload."""


class Ledger:
    def __init__(self, path: str | Path = ":memory:", *, read_only: bool = False) -> None:
        if read_only:
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            self._db = sqlite3.connect(uri, uri=True, timeout=15, isolation_level=None)
            self._db.execute("PRAGMA query_only=ON")
            return
        self._db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS fills (
                venue TEXT NOT NULL, symbol TEXT NOT NULL, trade_id TEXT NOT NULL,
                role TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL,
                price TEXT NOT NULL, mid TEXT NOT NULL, fee TEXT NOT NULL,
                timestamp_ms INTEGER, PRIMARY KEY (venue, symbol, trade_id)
            );
            CREATE TABLE IF NOT EXISTS cash_events (
                symbol TEXT NOT NULL, reference TEXT NOT NULL,
                kind TEXT NOT NULL, amount TEXT NOT NULL, timestamp_ms INTEGER,
                PRIMARY KEY (symbol, reference)
            );
            CREATE TABLE IF NOT EXISTS ledger_totals (
                symbol TEXT NOT NULL, metric TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (symbol, metric)
            );
            """
        )

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _writer(self):
        # Serialize read/compare/insert and the aggregate update across workers.
        if self._db.in_transaction:
            # Offline statement reconciliation wraps several normal lifecycle
            # calls in one transaction. A nested operation cannot commit it.
            self._db.execute("SAVEPOINT ledger_write")
            try:
                with localcontext() as ctx:
                    ctx.prec = 96
                    yield
            except BaseException:
                self._db.execute("ROLLBACK TO ledger_write")
                raise
            finally:
                self._db.execute("RELEASE ledger_write")
            return
        self._db.execute("BEGIN IMMEDIATE")
        with self._db, localcontext() as ctx:
            ctx.prec = 96
            yield

    def _totals(self, symbol: str) -> dict[str, Decimal]:
        rows = self._db.execute(
            "SELECT metric, value FROM ledger_totals WHERE symbol=?", (symbol,)
        )
        return {metric: Decimal(value) for metric, value in rows}

    def _increment(self, symbol: str, changes: dict[str, Decimal]) -> None:
        totals = self._totals(symbol)
        self._db.executemany(
            """INSERT INTO ledger_totals (symbol, metric, value) VALUES (?, ?, ?)
               ON CONFLICT (symbol, metric) DO UPDATE SET value=excluded.value""",
            [(symbol, key, _text(totals.get(key, ZERO) + delta)) for key, delta in changes.items()],
        )

    def fill_mid(self, venue: str, symbol: str, trade_id: str) -> Decimal | None:
        """Return the reference mid first booked for an exchange execution."""
        row = self._db.execute(
            "SELECT mid FROM fills WHERE venue=? AND symbol=? AND trade_id=?",
            (venue, symbol, trade_id),
        ).fetchone()
        return Decimal(row[0]) if row else None

    def record_fill(self, fill: Fill) -> bool:
        """Atomically book once. Return False on an identical exchange replay."""
        with self._writer():
            return self._record_fill_in_transaction(fill)

    def _record_fill_in_transaction(self, fill: Fill) -> bool:
        """Book within the caller's write transaction and 96-digit arithmetic context."""
        key = (
            _label(fill.venue, "venue"),
            _label(fill.symbol, "symbol"),
            _label(fill.trade_id, "trade_id"),
        )
        if fill.role not in ("maker", "hedge") or fill.side not in ("buy", "sell"):
            raise ValueError("invalid fill role or side")
        quantity = _number(fill.quantity, "quantity")
        price = _number(fill.price, "price")
        mid = _number(fill.mid, "mid")
        fee = _number(fill.fee, "fee", integer_places=36, fractional_places=36)
        if min(quantity, price, mid) <= ZERO:
            raise ValueError("fill quantity, price and reference mid must be positive")
        payload = (fill.role, fill.side, _text(quantity), _text(price), _text(mid),
                   _text(fee), _timestamp(fill.timestamp_ms))
        prior = self._db.execute(
            """SELECT role, side, quantity, price, mid, fee, timestamp_ms
               FROM fills WHERE venue=? AND symbol=? AND trade_id=?""", key
        ).fetchone()
        if prior is not None:
            if prior != payload:
                raise DuplicateEventError(f"conflicting fill {key}")
            return False
        self._db.execute(
            """INSERT INTO fills (venue, symbol, trade_id, role, side, quantity,
                                  price, mid, fee, timestamp_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", key + payload
        )
        signed_qty = quantity if fill.side == "buy" else -quantity
        execution = "maker_spread" if fill.role == "maker" else "hedge_execution"
        self._increment(fill.symbol, {
            f"{fill.role}_position": signed_qty,
            f"{fill.role}_mid_cost": signed_qty * mid,
            execution: signed_qty * (mid - price),
            "cash": -signed_qty * price - fee,
            "fees": fee,
        })
        return True

    def record_cash(
        self, symbol: str, reference: str, kind: str, amount: Decimal,
        timestamp_ms: int | None = None,
    ) -> bool:
        """Book signed funding, or nonnegative borrowing/operating cost/service income."""
        key = (_label(symbol, "symbol"), _label(reference, "reference"))
        if kind not in ("funding", "borrowing", "operating", "service_income"):
            raise ValueError("unknown cash category")
        amount = _number(amount, "amount", integer_places=36, fractional_places=36)
        if kind != "funding" and amount < ZERO:
            raise ValueError("use a nonnegative amount for this category")
        payload = (kind, _text(amount), _timestamp(timestamp_ms))
        with self._writer():
            prior = self._db.execute(
                "SELECT kind, amount, timestamp_ms FROM cash_events WHERE symbol=? AND reference=?",
                key,
            ).fetchone()
            if prior is not None:
                if prior != payload:
                    raise DuplicateEventError(f"conflicting cash event {key}")
                return False
            self._db.execute(
                """INSERT INTO cash_events (symbol, reference, kind, amount, timestamp_ms)
                   VALUES (?, ?, ?, ?, ?)""", key + payload
            )
            cash = -amount if kind in ("borrowing", "operating") else amount
            self._increment(symbol, {kind: amount, "cash": cash})
        return True

    def snapshot(self, symbol: str, mark: Decimal, *, require_activity: bool = False) -> Snapshot:
        _label(symbol, "symbol")
        mark = _number(mark, "mark")
        if mark <= ZERO:
            raise ValueError("mark must be positive")
        totals = self._totals(symbol)
        if require_activity and not totals:
            raise ValueError(f"no booked activity for {symbol}")
        maker = totals.get("maker_position", ZERO)
        hedge = totals.get("hedge_position", ZERO)
        cash = totals.get("cash", ZERO)
        with localcontext() as ctx:
            ctx.prec = 96
            maker_pnl = maker * mark - totals.get("maker_mid_cost", ZERO)
            hedge_pnl = hedge * mark - totals.get("hedge_mid_cost", ZERO)
            net = maker + hedge
            return Snapshot(
                symbol, mark, maker, hedge, net, totals.get("maker_spread", ZERO),
                totals.get("hedge_execution", ZERO), maker_pnl, hedge_pnl, maker_pnl + hedge_pnl,
                totals.get("fees", ZERO), totals.get("funding", ZERO), totals.get("borrowing", ZERO),
                totals.get("operating", ZERO), totals.get("service_income", ZERO), cash, cash + net * mark,
            )

    def reconcile(
        self, symbol: str, mark: Decimal, expected_maker: Decimal, expected_hedge: Decimal,
        tolerance: Decimal = ZERO, *, expected_cash: Decimal | None = None,
        cash_tolerance: Decimal = ZERO,
    ) -> Reconciliation:
        """Differences are booked minus external. Expected cash is the trading cash delta."""
        snapshot = self.snapshot(symbol, mark)
        return reconcile_snapshot(snapshot, expected_maker, expected_hedge, tolerance,
                                  expected_cash=expected_cash, cash_tolerance=cash_tolerance)


def reconcile_snapshot(
    snapshot: Snapshot, expected_maker: Decimal, expected_hedge: Decimal,
    tolerance: Decimal = ZERO, *, expected_cash: Decimal | None = None,
    cash_tolerance: Decimal = ZERO,
) -> Reconciliation:
    """Compare external positions and trading cash against one coherent snapshot."""
    tolerance = _number(tolerance, "tolerance")
    cash_tolerance = _number(cash_tolerance, "cash_tolerance")
    if min(tolerance, cash_tolerance) < ZERO:
        raise ValueError("tolerances must be nonnegative")
    with localcontext() as ctx:
        ctx.prec = 96
        maker = snapshot.maker_position - _number(expected_maker, "expected_maker", integer_places=38)
        hedge = snapshot.hedge_position - _number(expected_hedge, "expected_hedge", integer_places=38)
        cash = None
        if expected_cash is not None:
            cash = snapshot.cash - _number(expected_cash, "expected_cash", integer_places=56, fractional_places=36)
        ok = max(abs(maker), abs(hedge)) <= tolerance and (cash is None or abs(cash) <= cash_tolerance)
        return Reconciliation(ok, maker, hedge, cash)
