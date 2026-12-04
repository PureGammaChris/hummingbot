"""Single-pair paper OMS. Orders, trade deduplication and fills commit atomically.

A trade print supplies one volume budget across eligible prices in price/time order.
Optional displayed depth at entry consumes that budget before paper orders at its
price. This snapshot estimate omits external cancels, hidden size and network delay.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol


class DesiredQuote(Protocol):
    @property
    def side(self) -> str: ...
    @property
    def price(self) -> Decimal: ...
    @property
    def quantity(self) -> Decimal: ...
    @property
    def level(self) -> int: ...


@dataclass(frozen=True)
class PaperOrder:
    order_id: int
    side: str
    price: Decimal
    quantity: Decimal
    remaining: Decimal
    level: int
    created_ms: int


@dataclass(frozen=True)
class PaperFill:
    fill_id: str
    order_id: int
    side: str
    price: Decimal
    quantity: Decimal
    timestamp_ms: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS oms_orders (
    order_id INTEGER PRIMARY KEY,
    side TEXT NOT NULL, level INTEGER NOT NULL, price TEXT NOT NULL,
    quantity TEXT NOT NULL, remaining TEXT NOT NULL, created_ms INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open', 'filled', 'canceled'))
);
CREATE UNIQUE INDEX IF NOT EXISTS oms_active_slot ON oms_orders(side, level)
    WHERE status = 'open';
CREATE TABLE IF NOT EXISTS oms_queue (
    side TEXT NOT NULL, price TEXT NOT NULL, ahead TEXT NOT NULL,
    PRIMARY KEY(side, price)
);
CREATE TABLE IF NOT EXISTS oms_trades (
    trade_id TEXT PRIMARY KEY, side TEXT NOT NULL, price TEXT NOT NULL,
    quantity TEXT NOT NULL, timestamp_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oms_fills (
    fill_id TEXT PRIMARY KEY, trade_id TEXT NOT NULL, order_id INTEGER NOT NULL,
    side TEXT NOT NULL, price TEXT NOT NULL, quantity TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oms_fills_by_trade ON oms_fills(trade_id);
CREATE TABLE IF NOT EXISTS oms_batches (batch_id TEXT PRIMARY KEY, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oms_clock (id INTEGER PRIMARY KEY, timestamp_ms INTEGER NOT NULL);
"""


def _amount(value: Decimal, *, allow_zero: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected a finite Decimal")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError("amount outside permitted range")
    return value


def _text(value: Decimal) -> str:
    """Exact canonical decimal text for SQLite price keys and batch hashes."""
    fixed = format(value, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def _side(value: str) -> str:
    if value not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    return value


class PaperOMS:
    """Use one database per account and instrument. Public mutators serialize writers."""

    def __init__(self, db_path: str | Path):
        self._db = sqlite3.connect(db_path, timeout=15)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _advance_clock(self, timestamp_ms: int) -> None:
        if type(timestamp_ms) is not int or timestamp_ms < 0:
            raise ValueError("expected nonnegative integer timestamp_ms")
        row = self._db.execute("SELECT timestamp_ms FROM oms_clock WHERE id=1").fetchone()
        if row and timestamp_ms < row[0]:
            raise ValueError("out-of-order OMS event")
        self._db.execute("INSERT OR REPLACE INTO oms_clock VALUES (1, ?)", (timestamp_ms,))

    def active_orders(self) -> list[PaperOrder]:
        rows = self._db.execute("SELECT * FROM oms_orders WHERE status='open' ORDER BY order_id")
        return [
            PaperOrder(row["order_id"], row["side"], Decimal(row["price"]), Decimal(row["quantity"]),
                       Decimal(row["remaining"]), row["level"], row["created_ms"])
            for row in rows
        ]

    def sync_quotes(
        self, quotes: Iterable[DesiredQuote], now_ms: int, *,
        depth: Mapping[tuple[str, Decimal], Decimal] | None = None, batch_id: str | None = None,
    ) -> list[PaperOrder]:
        """Reconcile a complete quote set. Empty input cancels every active order.

        Matching price and original size retains priority and any partial fills.
        Supply an event-unique batch_id for idempotence across intervening fills.
        depth maps (resting side, price) to displayed external base size at entry.
        """
        desired = {}
        for quote in quotes:
            slot = (_side(quote.side), quote.level)
            if type(quote.level) is not int or quote.level < 0 or slot in desired:
                raise ValueError("invalid or repeated quote level")
            desired[slot] = (_amount(quote.price), _amount(quote.quantity))
        buys = [price for (side, _), (price, _) in desired.items() if side == "buy"]
        sells = [price for (side, _), (price, _) in desired.items() if side == "sell"]
        if buys and sells and max(buys) >= min(sells):
            raise ValueError("crossed desired quotes")
        depth = {(_side(side), _amount(price)): _amount(size, allow_zero=True)
                 for (side, price), size in (depth or {}).items()}

        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if batch_id is not None:
                if not isinstance(batch_id, str) or not batch_id:
                    raise ValueError("expected a nonempty batch_id")
                payload = [
                    now_ms,
                    [(s, l, _text(p), _text(q)) for (s, l), (p, q) in sorted(desired.items())],
                    [(s, _text(p), _text(q)) for (s, p), q in sorted(depth.items())],
                ]
                digest = hashlib.sha256(json.dumps(payload).encode()).hexdigest()
                saved = self._db.execute(
                    "SELECT digest FROM oms_batches WHERE batch_id=?", (batch_id,)
                ).fetchone()
                if saved:
                    if saved[0] != digest:
                        raise ValueError("conflicting quote batch_id")
                    return self.active_orders()
                self._db.execute("INSERT INTO oms_batches VALUES (?, ?)", (batch_id, digest))
            self._advance_clock(now_ms)
            for order in self.active_orders():
                slot = (order.side, order.level)
                if desired.get(slot) == (order.price, order.quantity):
                    del desired[slot]
                else:
                    self._db.execute("UPDATE oms_orders SET status='canceled' WHERE order_id=?",
                                     (order.order_id,))
            self._prune_queues()
            for (side, level), (price, quantity) in sorted(desired.items()):
                self._db.execute(
                    """INSERT INTO oms_orders(side,level,price,quantity,remaining,created_ms,status)
                       VALUES(?,?,?,?,?,?,'open')""",
                    (side, level, _text(price), _text(quantity), _text(quantity), now_ms),
                )
                self._db.execute("INSERT OR IGNORE INTO oms_queue VALUES (?, ?, ?)",
                                 (side, _text(price), _text(depth.get((side, price), Decimal(0)))))
            return self.active_orders()

    def _prune_queues(self) -> None:
        self._db.execute("""
            DELETE FROM oms_queue WHERE NOT EXISTS(
                SELECT 1 FROM oms_orders o WHERE o.status='open'
                AND o.side=oms_queue.side AND o.price=oms_queue.price
            )
        """)

    def process_trade(
        self, trade_id: str, aggressor_side: str, price: Decimal, quantity: Decimal, now_ms: int,
    ) -> list[PaperFill]:
        """Match a tape print once. Retries return the recorded fills for ledger catch-up."""
        if not isinstance(trade_id, str) or not trade_id:
            raise ValueError("expected a nonempty trade_id")
        fields = (_side(aggressor_side), _text(_amount(price)), _text(_amount(quantity)), now_ms)
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            old = self._db.execute(
                "SELECT side, price, quantity, timestamp_ms FROM oms_trades WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            if old:
                if tuple(old) != fields:
                    raise ValueError("conflicting trade_id")
                return self.fills(trade_id)
            self._advance_clock(now_ms)
            self._db.execute("INSERT INTO oms_trades VALUES (?, ?, ?, ?, ?)", (trade_id, *fields))
            resting_side = "sell" if aggressor_side == "buy" else "buy"
            eligible = [
                order for order in self.active_orders() if order.side == resting_side
                and (order.price <= price if resting_side == "sell" else order.price >= price)
            ]
            # active_orders is oldest first. Stable price sorting preserves FIFO for equal prices.
            eligible.sort(key=lambda order: order.price, reverse=resting_side == "buy")
            volume = quantity
            for order in eligible:
                queue_key = (order.side, _text(order.price))
                ahead = Decimal(self._db.execute(
                    "SELECT ahead FROM oms_queue WHERE side=? AND price=?", queue_key
                ).fetchone()[0])
                if ahead:
                    used = min(ahead, volume)
                    self._db.execute("UPDATE oms_queue SET ahead=? WHERE side=? AND price=?",
                                     (_text(ahead - used), *queue_key))
                    volume -= used
                if not volume:
                    break
                filled = min(order.remaining, volume)
                remaining = order.remaining - filled
                self._db.execute(
                    "UPDATE oms_orders SET remaining=?, status=? WHERE order_id=?",
                    (_text(remaining), "open" if remaining else "filled", order.order_id),
                )
                self._db.execute(
                    "INSERT INTO oms_fills VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (f"maker/{trade_id}/{order.order_id}", trade_id, order.order_id,
                     order.side, _text(order.price), _text(filled), now_ms),
                )
                volume -= filled
                if not volume:
                    break
            self._prune_queues()
            return self.fills(trade_id)

    def fills(self, trade_id: str | None = None) -> list[PaperFill]:
        """Return immutable fills in commit and matching order."""
        sql = "SELECT * FROM oms_fills"
        args = ()
        if trade_id is not None:
            sql += " WHERE trade_id=?"
            args = (trade_id,)
        return [
            PaperFill(row["fill_id"], row["order_id"], row["side"], Decimal(row["price"]),
                      Decimal(row["quantity"]), row["timestamp_ms"])
            for row in self._db.execute(sql + " ORDER BY rowid", args)
        ]
