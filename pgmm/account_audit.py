"""Read-only as-of account reconciliation against a private independent spot statement."""

from __future__ import annotations

import hashlib
import heapq
import json
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from threading import Lock


@dataclass(frozen=True)
class AccountLeg:
    role: str
    booked_base: Decimal
    booked_quote_cash: Decimal
    external_base: Decimal
    external_quote_cash: Decimal
    base_difference: Decimal
    quote_difference: Decimal


@dataclass(frozen=True)
class AccountAudit:
    ok: bool
    broken: bool
    issues: tuple[str, ...]
    cutoff_ms: int | None
    reference: str | None
    legs: tuple[AccountLeg, ...] = ()


@dataclass
class AccountAuditCursor:
    """Use one per journal/feed. Keep up to max_deferred_rows future receipts in memory.

    A full buffer leaves the next receipt unread and blocks admission until the
    cutoff advances. Rebuilding starts at the last verified checkpoint (or row
    one) and uses the same per-call scan budget throughout. This assumes an
    append-only journal; changing files requires rebuilding the cursor.
    """

    max_deferred_rows: int = 10_000
    _lock: Lock = field(default_factory=Lock, repr=False)
    _identity: tuple | None = None
    _cutoff: int = -1
    _digest: str = ""
    _references: dict = field(default_factory=dict)
    _reference_expiry: deque = field(default_factory=deque)
    _drift_cutoff: int | None = None
    _source: str | None = None
    _last_row: int = 0
    _baseline: int = -1
    _initialized: bool = False
    _future: list = field(default_factory=list)
    _totals: dict = field(default_factory=lambda: {
        "maker": [Decimal(0), Decimal(0)], "hedge": [Decimal(0), Decimal(0)]
    })


    def __post_init__(self):
        if type(self.max_deferred_rows) is not int or self.max_deferred_rows <= 0:
            raise ValueError("max_deferred_rows must be a positive integer")


class _Conflict(ValueError):
    """A validly identified source or journal contradicts the configured account scope."""


def _decimal(value) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("amounts require exact decimal strings")
    amount = Decimal(value)
    if not amount.is_finite() or (amount and (amount.adjusted() >= 56 or amount.as_tuple().exponent < -36)):
        raise ValueError("amount exceeds supported precision")
    return amount


def _accounts(rows, scope, cutoff, *, baseline=False):
    if not isinstance(rows, list) or len(rows) != 2:
        raise _Conflict("expected both dedicated venue accounts")
    result = {}
    for row in rows:
        role = row["role"]
        if role in result or scope.get(role) != (row["venue"], row["subaccount"]):
            raise _Conflict("account identity or role mismatches configured scope")
        if not baseline and (type(row["cutoff_ms"]) is not int or row["cutoff_ms"] != cutoff):
            raise _Conflict("account cutoffs differ")
        if row.get("unconverted_fees", []) != []:
            raise _Conflict("account statement contains unconverted or unknown fees")
        result[role] = [_decimal(row["base_delta"]), _decimal(row["quote_cash_delta"])]
    return result


def _initialize(db, cursor, scope, symbol, cutoff):
    # An independently reconciled two-account snapshot is the only aggregate
    # that can stand in for historical receipts with unproven execution times.
    row = db.execute("""
        SELECT b.fill_rowid,b.cutoff_ms,r.statement FROM live_audit_baselines b
        JOIN live_recoveries r ON r.reference=b.reference WHERE b.scope_verified=1 ORDER BY b.cutoff_ms DESC LIMIT 1
    """).fetchone()
    if row:
        last_row, baseline, raw = row
        if cutoff < baseline:
            raise ValueError("snapshot precedes independent reconciliation baseline")
        prior = json.loads(raw)
        if prior["symbol"] != symbol:
            raise _Conflict("baseline symbol differs")
        cursor._totals = _accounts(prior["accounts"], scope, baseline, baseline=True)
        cursor._last_row = last_row
        cursor._baseline = baseline
    cursor._initialized = True


def _advance(db, cursor, scope, symbol, cutoff, max_rows, now_ms):
    if not cursor._initialized:
        _initialize(db, cursor, scope, symbol, cutoff)
    highwater = db.execute("SELECT COALESCE(MAX(rowid),0) FROM fills").fetchone()[0]
    if highwater < cursor._last_row:
        raise _Conflict("live journal receipt history regressed")
    budget = max_rows
    while cursor._future and cursor._future[0][0] <= cutoff:
        if budget == 0:
            return False
        budget -= 1
        _, _, role, base, cash = heapq.heappop(cursor._future)
        cursor._totals[role][0] += base
        cursor._totals[role][1] += cash
    if budget == 0:
        return cursor._last_row == highwater
    rows = db.execute("""
        SELECT f.rowid, f.venue,f.symbol,f.role,f.side,f.quantity,f.price,f.fee,
               t.timestamp_ms, o.role,o.side,o.symbol,o.venue
        FROM fills f LEFT JOIN live_matches m USING (venue,symbol,trade_id)
        LEFT JOIN live_orders o ON o.client_id=m.client_id
        LEFT JOIN live_execution_times t ON t.venue=f.venue AND t.symbol=f.symbol AND t.trade_id=f.trade_id
        WHERE f.rowid>? ORDER BY f.rowid LIMIT ?
    """, (cursor._last_row, budget))
    for rowid, venue, pair, role, side, qty, price, fee, ts, order_role, order_side, order_pair, order_venue in rows:
        if (role not in scope or scope[role][0] != venue or pair != symbol or side not in ("buy", "sell")
                or (order_role, order_side, order_pair, order_venue) != (role, side, pair, venue)):
            raise _Conflict("orphaned execution or order account attribution mismatch")
        if type(ts) is not int or ts < 0:
            raise _Conflict("native execution time missing; verified recovery baseline required")
        if ts > now_ms:
            raise ValueError("exchange execution time is ahead of current UTC clock")
        if ts <= cursor._baseline:
            raise _Conflict("late execution predates independently reconciled baseline")
        base, px, cost = _decimal(qty), _decimal(price), _decimal(fee)
        if min(base, px) <= 0:
            raise _Conflict("invalid booked quantity or price")
        if side == "sell":
            base = -base
        cash = -base * px - cost
        if ts <= cutoff:
            cursor._totals[role][0] += base
            cursor._totals[role][1] += cash
        else:
            if len(cursor._future) >= cursor.max_deferred_rows:
                # Rows are in commit order. A later row could be a delayed fill
                # with an earlier execution time, so this cutoff cannot pass.
                return False
            heapq.heappush(cursor._future, (ts, rowid, role, base, cash))
        cursor._last_row = rowid
    return cursor._last_row == highwater


def audit_snapshot(
    db_path, statement, *, symbol: str, maker_venue: str, maker_subaccount: str,
    hedge_venue: str, hedge_subaccount: str, now_ms: int, max_age_ms: int,
    base_tolerance: Decimal = Decimal(0), quote_tolerance: Decimal = Decimal(0),
    settlement_grace_ms: int = 0, cursor: AccountAuditCursor | None = None, max_rows: int = 5000,
) -> AccountAudit:
    """Return per-role differences as booked minus external.

    Per-account external deltas cover executions from the journal's trading inception,
    including fees. Exclude unrelated transfers, funding and non-trade adjustments.
    Reuse cursor across polls, including polls with an unchanged cutoff, to catch
    subsequently delivered native executions. No API credentials or remote queries.
    """
    if type(now_ms) is not int or now_ms < 0 or type(max_age_ms) is not int or max_age_ms <= 0:
        raise ValueError("invalid UTC clock or age limit")
    if type(max_rows) is not int or not 1 <= max_rows < 2**63:
        raise ValueError("invalid scan budget")
    if type(settlement_grace_ms) is not int or not 0 <= settlement_grace_ms < max_age_ms:
        raise ValueError("invalid settlement grace")
    if any(not isinstance(v, Decimal) or not v.is_finite() or v < 0 for v in (base_tolerance, quote_tolerance)):
        raise ValueError("invalid per-account tolerances")
    scope = {"maker": (maker_venue, maker_subaccount), "hedge": (hedge_venue, hedge_subaccount)}
    if maker_venue == hedge_venue or not all(isinstance(v, str) and v.strip() == v and v for v in
                                               (symbol, maker_venue, maker_subaccount, hedge_venue, hedge_subaccount)):
        raise ValueError("invalid dedicated account scope")
    cursor = cursor or AccountAuditCursor()
    cutoff = None
    reference = None
    try:
        source, reference, cutoff = statement["source"], statement["reference"], statement["cutoff_ms"]
        if any(not isinstance(v, str) or not v.strip() for v in (source, reference)):
            raise ValueError("missing independent source or reference")
        if type(cutoff) is not int or cutoff < 0 or not 0 <= now_ms - cutoff <= max_age_ms:
            raise ValueError("unavailable, stale or future cutoff")
        if statement["symbol"] != symbol:
            raise _Conflict("snapshot symbol mismatch")
        external = _accounts(statement["accounts"], scope, cutoff)
        normalized = json.dumps([source, symbol, cutoff,
            [(role, scope[role], *(v.as_integer_ratio() for v in external[role])) for role in sorted(scope)]])
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        path = Path(db_path).resolve()
        stat = path.stat()
        identity = (str(path), stat.st_dev, stat.st_ino, symbol, *scope.values())
        with cursor._lock, localcontext() as ctx:
            ctx.prec = 96
            if cursor._identity is not None and cursor._identity != identity:
                raise _Conflict("journal identity or configured scope changed")
            if cursor._source is not None and source != cursor._source:
                raise _Conflict("independent snapshot source changed")
            if cutoff < cursor._cutoff:
                raise ValueError("snapshot cutoff moved backward")
            if cutoff == cursor._cutoff and digest != cursor._digest:
                raise _Conflict("conflicting account evidence at same cutoff")
            # Enforce immutable references throughout the usable freshness window
            # without retaining every reference for the strategy's lifetime.
            while cursor._reference_expiry and cursor._reference_expiry[0][0] < now_ms - max_age_ms:
                _, expired = cursor._reference_expiry.popleft()
                cursor._references.pop(expired, None)
            if reference in cursor._references and cursor._references[reference] != digest:
                raise _Conflict("account evidence reference reused with different contents")
            if reference not in cursor._references:
                cursor._reference_expiry.append((cutoff, reference))
            cursor._references[reference] = digest
            cursor._identity, cursor._source = identity, source
            cursor._cutoff, cursor._digest = cutoff, digest
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                if not _advance(db, cursor, scope, symbol, cutoff, max_rows, now_ms):
                    raise ValueError("catching up with committed journal receipts")
            legs = tuple(AccountLeg(role, *cursor._totals[role], *external[role],
                                    cursor._totals[role][0] - external[role][0],
                                    cursor._totals[role][1] - external[role][1]) for role in ("maker", "hedge"))
            drift = any(abs(leg.base_difference) > base_tolerance or abs(leg.quote_difference) > quote_tolerance
                        for leg in legs)
            if drift and cursor._drift_cutoff is None:
                cursor._drift_cutoff = cutoff
            if not drift:
                cursor._drift_cutoff = None
            return AccountAudit(not drift, drift and now_ms - cursor._drift_cutoff >= settlement_grace_ms,
                                ("dedicated account balance discrepancy",) if drift else (), cutoff, reference, legs)
    except (_Conflict, ValueError, KeyError, TypeError, InvalidOperation, sqlite3.Error, OSError) as exc:
        return AccountAudit(False, isinstance(exc, _Conflict), (str(exc),),
                            cutoff if type(cutoff) is int else None, reference if isinstance(reference, str) else None)
