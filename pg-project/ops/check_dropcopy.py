"""Offline reconciliation of scoped FIX 4.4 spot LIMIT execution reports."""

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

D = Decimal
ZERO = D(0)
# Resending can change framing, send time, the last processed sequence and
# the transport signature. Keep participant IDs and all business tags intact.
TRANSPORT = {"9", "10", "34", "43", "52", "89", "93", "97", "122", "369", "370"}
STATUSES = {"0": "open", "1": "open", "2": "filled", "4": "cancelled", "8": "rejected", "C": "cancelled"}


class Invalid(Exception):
    """Error code safe to share beyond the private acceptance environment."""


def require(condition, code):
    if not condition:
        raise Invalid(code)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def number(value):
    require(isinstance(value, str) and len(value) <= 128, "invalid_decimal")
    try:
        n = D(value)
    except InvalidOperation as exc:
        raise Invalid("invalid_decimal") from exc
    require(n.is_finite() and (n == 0 or (n.adjusted() < 40 and n.as_tuple().exponent >= -40)), "invalid_decimal")
    return n


def fix_time(value):
    match = re.fullmatch(r"(\d{8}-\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?", value)
    require(match, "invalid_fix_time")
    try:
        dt = datetime.strptime(match[1], "%Y%m%d-%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise Invalid("invalid_fix_time") from exc
    return int(dt.timestamp()) * 1000 + int((match[2] or "").ljust(3, "0")[:3])


def unique_keys(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_json_tag")
    return obj


@dataclass(frozen=True)
class Scope:
    account: str
    maker: str
    hedge: str
    venue: str
    symbol: str
    start_ms: int
    end_ms: int

    def validate(self, journal):
        require(all(isinstance(s, str) and s.strip() == s and s for s in
                    (self.account, self.maker, self.hedge, self.venue, self.symbol)), "invalid_scope")
        require(self.maker != self.hedge and self.venue in (self.maker, self.hedge), "invalid_venue_scope")
        require(0 <= self.start_ms < self.end_ms <= 2**63-1 and self.symbol.count("-") == 1, "invalid_window_or_pair")
        require(journal.name == f"pg-{self.account}-{self.maker}-{self.hedge}-{self.symbol}.sqlite3",
                "journal_scope_name_mismatch")


def extract(path, scope):
    scope.validate(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        # A dedicated strategy DB belongs to exactly one pair and two configured
        # roles. A filename alone does not establish its contents' provenance.
        allowed = {("maker", scope.maker, scope.symbol), ("hedge", scope.hedge, scope.symbol)}
        observed = db.execute("""
            SELECT DISTINCT role,venue,symbol FROM live_orders
            UNION SELECT DISTINCT role,venue,symbol FROM fills
        """)
        require(all(tuple(row) in allowed for row in observed), "journal_scope_mismatch")
        selector = (scope.venue, scope.symbol, scope.start_ms, scope.end_ms)
        orders = db.execute("""
            SELECT client_id,exchange_id,side,quantity,price,filled_quantity,status,role,created_ms FROM live_orders
            WHERE venue=? AND symbol=? AND created_ms>=? AND created_ms<? ORDER BY client_id
        """, selector).fetchall()
        # Include every fill in the time window, plus every match of each selected order,
        # including any missing from the ledger or posted outside the requested interval.
        fills = db.execute("""
            SELECT f.trade_id,m.client_id,m.gross_quantity,f.price,f.fee,f.quantity,f.side,f.role,f.timestamp_ms
            FROM fills f LEFT JOIN live_matches m USING (venue,symbol,trade_id)
            WHERE f.venue=? AND f.symbol=? AND f.timestamp_ms>=? AND f.timestamp_ms<? ORDER BY f.trade_id
        """, selector).fetchall()
        matches = db.execute("""
            SELECT m.trade_id,m.client_id FROM live_orders o JOIN live_matches m
            ON (m.venue,m.symbol,m.client_id)=(o.venue,o.symbol,o.client_id)
            WHERE o.venue=? AND o.symbol=? AND o.created_ms>=? AND o.created_ms<? ORDER BY m.trade_id
        """, selector).fetchall()
        unsent = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_unsent'").fetchone():
            for cid, status, exchange_id, filled, has_match in db.execute("""
                SELECT u.client_id,o.status,o.exchange_id,o.filled_quantity,m.client_id IS NOT NULL
                FROM live_unsent u
                LEFT JOIN live_orders o ON o.client_id=u.client_id
                LEFT JOIN live_matches m ON m.client_id=u.client_id
            """):
                require(status == "rejected" and exchange_id is None and not has_match and number(filled) == ZERO,
                        "invalid_local_unsent_proof")
                unsent.add(cid)
    return orders, fills, matches, unsent


def reconcile_fix(raw, scope, orders, fills, *, trade_id_tag, require_fees, counts, errors, unsent):
    seen = {}
    order_reports, verified_limit_orders, terminal, matched = set(), set(), {}, set()
    cumulative = Counter()
    base, quote = scope.symbol.split("-")
    for line in raw.splitlines():
        require(line.strip(), "blank_fix_record")
        tags = json.loads(line, object_pairs_hook=unique_keys)
        require(isinstance(tags, dict) and all(k.isdigit() and isinstance(v, str) for k, v in tags.items()),
                "expected_string_fix_tag_map")
        require(all(tags.get(k) for k in ("8","35","1","207","55","11","37","17","150","39","38","44","54","14","151","60")),
                "required_fix_tag_missing")
        require((tags["8"], tags["35"]) == ("FIX.4.4", "8"), "unsupported_message")
        require((tags["1"], tags["207"], tags["55"]) == (scope.account, scope.venue, scope.symbol), "fix_scope_mismatch")
        ts = fix_time(tags["60"])
        require(scope.start_ms <= ts < scope.end_ms, "fix_outside_window")
        counts["messages"] += 1
        eid = tags["17"]
        economics = {k: v for k, v in tags.items() if k not in TRANSPORT}
        if eid in seen:
            require(economics == seen[eid], "conflicting_execution_report_replay")
            counts["identical_replays"] += 1
            continue
        seen[eid] = economics
        kind, status = tags["150"], tags["39"]
        require(kind not in ("G","H") and "19" not in tags and tags.get("20","0") == "0",
                "unsupported_trade_correction_or_cancel")
        require(tags.get("136", "0") == "0" and not ({"137","138","139"} & tags.keys()),
                "unsupported_misc_fee_group")
        require((kind == "F" and status in ("1","2")) or
                (kind == status and status in ("0","4","8","C")), "unsupported_execution_lifecycle")
        require("41" not in tags or kind in ("4","C"), "unsupported_replacement")
        cid = tags.get("41", tags["11"])
        require(cid not in unsent and tags["11"] not in unsent, "fix_report_for_local_unsent_order")
        require(cid not in terminal, "report_after_terminal_state")
        order_reports.add(cid)
        qty, limit_price, cum, leaves = (number(tags[k]) for k in ("38","44","14","151"))
        require(qty > 0 and limit_price > 0 and ZERO <= cum <= qty and leaves >= ZERO, "invalid_order_amounts")
        side = {"1": "buy", "2": "sell"}.get(tags["54"])
        require(side and ("40" not in tags or tags["40"] == "2"), "unsupported_order_type_or_side")
        if "40" in tags:
            verified_limit_orders.add(cid)
        require("15" not in tags or tags["15"] == quote, "order_currency_mismatch")
        order = orders.get(cid)
        if order:
            _, exchange_id, db_side, db_qty, db_limit, _, _, _, _ = order
            if (side, qty, limit_price) != (db_side, number(db_qty), number(db_limit)):
                errors["order_terms_mismatch"] += 1
            if exchange_id != tags["37"] and not (kind == "8" and exchange_id is None and tags["37"] == "NONE"):
                errors["exchange_order_id_mismatch"] += 1

        fee, base_fee = None, ZERO
        if any(k in tags for k in ("12", "13", "479")):
            require(tags.get("13") == "3" and tags.get("479") in (base, quote) and "12" in tags,
                    "unsupported_fee_denomination_or_type")
            commission = number(tags["12"])
            if kind != "F":
                require(commission == ZERO, "unsupported_non_trade_commission")
            else:
                base_fee = commission if tags["479"] == base else ZERO
                fee = commission

        if kind == "F":
            require(all(tags.get(k) for k in (trade_id_tag, "31","32")), "required_execution_fields_missing")
            tid = tags[trade_id_tag]
            require(tid not in matched, "duplicate_trade_id_with_distinct_execution_id")
            matched.add(tid)
            price, last = number(tags["31"]), number(tags["32"])
            require(price > 0 and last > 0, "invalid_execution_amounts")
            require(price <= limit_price if side == "buy" else price >= limit_price, "execution_violates_limit")
            cumulative[cid] += last
            require(status != "1" or cum < qty, "partial_status_at_full_quantity")
            counts["partial_fills" if status == "1" else "completing_fills"] += 1
            if base_fee != ZERO:
                fee = base_fee * price
            if fee is None:
                counts["fees_unreported"] += 1
                if require_fees:
                    errors["missing_fee"] += 1
            if tid in fills:
                _, owner, gross, db_px, db_fee, net, db_side, _, _ = fills[tid]
                if (owner, number(gross), number(db_px), db_side) != (cid, last, price, side):
                    errors["execution_terms_mismatch"] += 1
                if fee is not None:
                    counts["fees_compared"] += 1
                    expected_net = last - base_fee if side == "buy" else last + base_fee
                    if (fee, expected_net) != (number(db_fee), number(net)):
                        errors["fee_or_net_quantity_mismatch"] += 1
        else:
            require(number(tags.get("32","0")) == ZERO, "non_trade_report_has_execution_quantity")
            if kind == "0":
                require(cum == ZERO, "new_status_after_trade")
            if kind == "8":
                require(cum == ZERO, "rejected_after_fill")
        require(cum == cumulative[cid], "inconsistent_running_cumulative_quantity")
        if status in ("2","4","8","C"):
            require(leaves == ZERO and (status != "2" or cum == qty), "invalid_terminal_quantities")
            terminal[cid] = (STATUSES[status], cum)
        else:
            require(leaves == qty - cum, "invalid_leaves_quantity")
    counts.update({"reported_orders":len(order_reports), "reported_fills":len(matched), "terminal_orders":len(terminal)})
    for key, discrepancy in (
        ("missing_fix_orders", orders.keys() - order_reports), ("unexpected_fix_orders", order_reports - orders.keys()),
        ("missing_fix_fills", fills.keys() - matched), ("unexpected_fix_fills", matched - fills.keys()),
        ("missing_terminal_reports", order_reports - terminal.keys()),
        ("missing_limit_order_type", order_reports - verified_limit_orders),
    ):
        if discrepancy:
            errors[key] += len(discrepancy)
    for cid in orders.keys() & terminal.keys():
        if terminal[cid] != (orders[cid][6], number(orders[cid][5])):
            errors["journal_terminal_mismatch"] += 1


def check(path, journal, scope, trade_id_tag="17", require_fees=False):
    errors, counts = Counter(), Counter()
    report = {"schema": 1, "check": "fix44_dropcopy", "scope_sha256": digest(vars(scope)),
              "trade_id_tag": trade_id_tag, "require_fees": require_fees}
    try:
        require(isinstance(trade_id_tag,str) and trade_id_tag.isdigit(), "invalid_trade_id_tag")
        raw = path.read_bytes()
        report["fix_sha256"] = hashlib.sha256(raw).hexdigest()
        raw_orders, raw_fills, raw_matches, unsent = extract(journal, scope)
        local_unsent = sorted(r[0] for r in raw_orders if r[0] in unsent)
        # Historic receipts with no excluded intents retain their original digest.
        extract_rows = [raw_orders, raw_fills, raw_matches]
        if local_unsent:
            extract_rows.append(local_unsent)
        report["journal_extract_sha256"] = digest(extract_rows)
        orders = {r[0]: r for r in raw_orders if r[0] not in unsent}
        fills = {r[0]: r for r in raw_fills}
        counts.update({"journal_orders":len(orders), "journal_fills":len(fills), "local_unsent":len(local_unsent)})
        require(orders and fills, "window_requires_orders_and_fills")
        require({(r[0], r[1]) for r in raw_fills} == set(raw_matches), "journal_order_fill_window_mismatch")
        require(all(r[1] in orders for r in raw_fills), "journal_fill_missing_order")
        role = "maker" if scope.venue == scope.maker else "hedge"
        require(all(r[7] == role for r in (*raw_orders,*raw_fills)), "journal_role_mismatch")
        with localcontext() as ctx:
            ctx.prec = 128
            reconcile_fix(raw, scope, orders, fills, trade_id_tag=trade_id_tag, require_fees=require_fees,
                          counts=counts, errors=errors, unsent=unsent)
    except Invalid as exc:
        errors[str(exc)] += 1
    except (OSError, ValueError, sqlite3.Error, UnicodeError, ArithmeticError):
        errors["unreadable_or_malformed_input"] += 1
    return {**report, "ok":not errors, "counts":dict(counts), "errors":dict(errors)}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--fix", type=Path, required=True)
    cli.add_argument("--journal", type=Path, required=True)
    for name in ("account","maker","hedge","venue","symbol"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--start-ms", type=int, required=True)
    cli.add_argument("--end-ms", type=int, required=True)
    cli.add_argument("--trade-id-tag", default="17")
    cli.add_argument("--require-fees", action="store_true")
    a = cli.parse_args(argv)
    report = check(a.fix, a.journal, Scope(a.account,a.maker,a.hedge,a.venue,a.symbol,a.start_ms,a.end_ms),
                   a.trade_id_tag, a.require_fees)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
