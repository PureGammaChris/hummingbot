"""Paper hedge venue confirmations, kept independently from the trading ledger."""

import sqlite3
from collections.abc import Iterator
from decimal import Decimal, localcontext
from pathlib import Path

from .ledger import DuplicateEventError, Fill, Ledger, Reconciliation, reconcile_snapshot
from .oms import PaperOMS


class ReceiptJournal:
    """One writer per connection. Record the venue confirmation before posting its ledger entry."""

    def __init__(self, directory: Path) -> None:
        self._db = sqlite3.connect(directory / "hedge-receipts.sqlite", timeout=15)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS receipts (
                venue TEXT NOT NULL, symbol TEXT NOT NULL, trade_id TEXT NOT NULL,
                side TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL,
                mid TEXT NOT NULL, fee TEXT NOT NULL, timestamp_ms INTEGER,
                PRIMARY KEY (venue, symbol, trade_id)
            )
        """)

    def close(self) -> None:
        self._db.close()

    @staticmethod
    def _fill(row: tuple) -> Fill:
        venue, symbol, trade_id, side, quantity, price, mid, fee, ts = row
        return Fill(venue, trade_id, symbol, "hedge", side, Decimal(quantity),
                    Decimal(price), Decimal(mid), Decimal(fee), ts)

    def record(self, fill: Fill) -> bool:
        if fill.role != "hedge" or fill.side not in ("buy", "sell"):
            raise ValueError("expected a hedge execution")
        if any(not isinstance(s, str) or not s or s != s.strip() for s in (fill.venue, fill.symbol, fill.trade_id)):
            raise ValueError("invalid hedge receipt identifier")
        amounts = (fill.quantity, fill.price, fill.mid, fill.fee)
        if any(type(v) not in (Decimal, int) or not Decimal(v).is_finite() for v in amounts):
            raise ValueError("hedge receipt requires finite decimal amounts")
        if min(fill.quantity, fill.price, fill.mid) <= 0:
            raise ValueError("hedge receipt price, quantity and mid must be positive")
        if fill.timestamp_ms is not None and (type(fill.timestamp_ms) is not int or not 0 <= fill.timestamp_ms < 2**63):
            raise ValueError("invalid hedge execution timestamp")
        key = (fill.venue, fill.symbol, fill.trade_id)
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            prior = self._db.execute(
                "SELECT * FROM receipts WHERE venue=? AND symbol=? AND trade_id=?", key
            ).fetchone()
            if prior:
                if self._fill(prior) != fill:
                    raise DuplicateEventError(f"conflicting hedge venue receipt {key}")
                return False
            self._db.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*key, fill.side, *(str(v) for v in amounts), fill.timestamp_ms),
            )
        return True

    def fills(self, symbol: str) -> Iterator[Fill]:
        rows = self._db.execute("SELECT * FROM receipts WHERE symbol=? ORDER BY rowid", (symbol,))
        for row in rows:
            yield self._fill(row)

    def check(self, oms: PaperOMS, ledger: Ledger, symbol: str, mark: Decimal,
              maker_fee_bps: Decimal) -> Reconciliation:
        """Compare end-of-run maker/hedge inventory and fill-derived cash at a common cutoff."""
        if not Decimal(maker_fee_bps).is_finite():
            raise ValueError("maker fee rate must be finite")
        with localcontext() as ctx:
            ctx.prec = 96
            maker_position = hedge_position = trading_cash = Decimal(0)
            for fill in oms.fills():
                signed = fill.quantity if fill.side == "buy" else -fill.quantity
                maker_position += signed
                fee = fill.quantity * fill.price * maker_fee_bps / 10000
                trading_cash -= signed * fill.price + fee
            for receipt in self.fills(symbol):
                signed = receipt.quantity if receipt.side == "buy" else -receipt.quantity
                hedge_position += signed
                trading_cash -= signed * receipt.price + receipt.fee
            snapshot = ledger.snapshot(symbol, mark)
            # Funding and non-trade costs are separate journals. This comparison
            # isolates execution cash and checks both legs against venue records.
            nontrade_cash = snapshot.funding + snapshot.service_income - snapshot.borrowing - snapshot.operating
            return reconcile_snapshot(snapshot, maker_position, hedge_position,
                                      expected_cash=trading_cash + nontrade_cash)
