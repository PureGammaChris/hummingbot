"""Reconcile a synthetic gateway after a strategy worker crash, entirely offline.

Source A is a real SQLite strategy journal in a separate process. Source B is
a fixed engine-side drop-copy scenario and account statement. Source B never
reads SQLite. The process exits via os._exit between maker fills, skipping
normal shutdown. All state lives inside a fresh temporary directory.
"""

import json
import os
import sys
from contextlib import closing
from copy import deepcopy
from decimal import Decimal as D
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT.parent))
sys.path.insert(0, str(PROJECT / "ops"))

from check_dropcopy import Scope, check
from pgmm.ledger import Fill
from pgmm.live_journal import LiveJournal
from pgmm.recover import recover

ACCOUNT = "synthetic"
MAKER = "sim-maker"
HEDGE = "sim-hedge"
PAIR = "UNIT-TEST"
CRASH = 73


def expect(condition, message):
    if not condition:
        raise RuntimeError(message)


def worker(db):
    journal = LiveJournal(db)
    expect(journal.authorize_start(), "pristine synthetic journal did not authorize startup")
    journal.begin("m1", MAKER, PAIR, "maker", "buy", D("2"), D("100"), 1000)
    journal.accept("m1", "em1")
    first = Fill(MAKER, "fm1", PAIR, "maker", "buy", D(".4"), D("100"), D("100"), D(".04"), 1200)
    expect(journal.record_fill("m1", first), "first fill missing")
    expect(not journal.record_fill("m1", first), "strategy replay double posted")
    journal.begin("h1", HEDGE, PAIR, "hedge", "sell", D(".4"), D("101"), 1250)
    journal.accept("h1", "eh1")
    journal.record_fill("h1", Fill(HEDGE, "fh1", PAIR, "hedge", "sell", D(".4"),
                                   D("101"), D("100"), D(".0404"), 1300))
    journal.finish("h1", "filled")
    os._exit(CRASH)


def engine_reports():
    common = {"8": "FIX.4.4", "35": "8", "1": ACCOUNT, "55": PAIR, "40": "2"}
    maker = common | {"207": MAKER, "54": "1", "11": "m1", "37": "em1", "38": "2", "44": "100"}
    hedge = common | {"207": HEDGE, "54": "2", "11": "h1", "37": "eh1", "38": ".4", "44": "101"}
    trade = {"150": "F", "13": "3", "479": "TEST"}
    first = maker | trade | {"17": "r02", "1003": "fm1", "39": "1", "14": ".4", "151": "1.6",
                             "32": ".4", "31": "100", "12": ".04", "60": "19700101-00:00:01.200"}
    return {
        MAKER: [
            maker | {"17": "r01", "150": "0", "39": "0", "14": "0", "151": "2", "60": "19700101-00:00:01.010"},
            first, first | {"43": "Y", "34": "42"},
            maker | trade | {"17": "r03", "1003": "fm2", "39": "1", "14": ".7", "151": "1.3",
                             "32": ".3", "31": "99", "12": ".0297", "60": "19700101-00:00:01.400"},
            maker | {"17": "r04", "11": "cancel-m1", "41": "m1", "150": "4", "39": "4",
                     "14": ".7", "151": "0", "60": "19700101-00:00:01.500"},
        ],
        HEDGE: [
            hedge | {"17": "r05", "150": "0", "39": "0", "14": "0", "151": ".4", "60": "19700101-00:00:01.255"},
            hedge | trade | {"17": "r06", "1003": "fh1", "39": "2", "14": ".4", "151": "0",
                             "32": ".4", "31": "101", "12": ".0404", "60": "19700101-00:00:01.300"},
        ],
    }


def engine_statement():
    def receipt(venue, cid, tid, side, qty, price, fee, time_ms):
        return {"venue": venue, "subaccount": ACCOUNT, "client_id": cid, "exec_id": tid, "event_type": "trade",
                "side": side, "last_qty": qty, "last_px": price, "base_fee": "0", "quote_fee": fee,
                "reference_mid": "100", "timestamp_ms": time_ms}

    return {
        "reference": "SYNTHETIC-REHEARSAL-1", "source": "synthetic-engine", "symbol": PAIR,
        "cutoff_ms": 1800, "mark": "100",
        "accounts": [
            {"role": "maker", "venue": MAKER, "subaccount": ACCOUNT, "open_client_ids": [],
             "base_delta": ".7", "quote_cash_delta": "-69.7697"},
            {"role": "hedge", "venue": HEDGE, "subaccount": ACCOUNT, "open_client_ids": [],
             "base_delta": "-.4", "quote_cash_delta": "40.3596"},
        ],
        "orders": [
            {"venue": MAKER, "subaccount": ACCOUNT, "client_id": "m1", "exchange_id": "em1",
             "status": "cancelled", "cum_qty": ".7"},
            {"venue": HEDGE, "subaccount": ACCOUNT, "client_id": "h1", "exchange_id": "eh1",
             "status": "filled", "cum_qty": ".4"},
        ],
        "fills": [
            receipt(MAKER, "m1", "fm1", "buy", ".4", "100", ".04", 1200),
            receipt(MAKER, "m1", "fm2", "buy", ".3", "99", ".0297", 1400),
            receipt(HEDGE, "h1", "fh1", "sell", ".4", "101", ".0404", 1300),
        ],
    }


def assess(directory, db, venue, reports):
    path = directory / (venue + ".jsonl")
    path.write_text("".join(json.dumps(tags, sort_keys=True) + "\n" for tags in reports), encoding="utf-8")
    return check(path, db, Scope(ACCOUNT, MAKER, HEDGE, venue, PAIR, 1000, 2000),
                 trade_id_tag="1003", require_fees=True)


def expect_rejected(journal, statement):
    try:
        recover(journal, statement, apply=True)
    except ValueError:
        return
    raise RuntimeError("invalid or replayed recovery statement accepted")


def rehearse(directory):
    db = directory / f"pg-{ACCOUNT}-{MAKER}-{HEDGE}-{PAIR}.sqlite3"
    child = get_context("spawn").Process(target=worker, args=(db,))
    child.start()
    child.join(20)
    if child.is_alive():
        child.kill()
        child.join()
        raise RuntimeError("synthetic worker did not reach its crash point")
    expect(child.exitcode == CRASH, "worker failed before the intended crash")
    reports, statement = engine_reports(), engine_statement()
    initial = assess(directory, db, MAKER, reports[MAKER])
    expect(initial["errors"].get("unexpected_fix_fills") == 1, "independent drop-copy missed divergent state")

    with closing(LiveJournal(db)) as journal:
        expect(not journal.authorize_start(), "crashed worker permitted unreconciled startup")
        journal.halt("synthetic restart with open order")
        before = journal.snapshot(PAIR, D("100"))
        expect(before.net_position == D("0") and len(journal.active_orders()) == 1, "crash state mismatch")
        dry_run = recover(journal, statement)
        expect(not dry_run["applied"] and journal.snapshot(PAIR, D("100")) == before and journal.halt_reason(),
               "recovery dry run changed trading state")
        bad = deepcopy(statement)
        bad["accounts"][0]["quote_cash_delta"] = "-69"
        expect_rejected(journal, bad)
        expect(journal.snapshot(PAIR, D("100")) == before and not journal.authorize_start(),
               "failed reconciliation changed balances or granted startup")
        applied = recover(journal, statement, apply=True)
        settled = journal.snapshot(PAIR, D("100"))
        expect(applied["sha256"] == dry_run["sha256"], "dry run and commit verified different statements")
        expect(not journal.active_orders() and not journal.halt_reason() and settled.net_position == D(".3")
               and settled.cash == D("-29.4101"), "recovered inventory or cash diverged")
    with closing(LiveJournal(db)) as journal:
        expect(journal.authorize_start(), "verified recovery did not issue one start grant")
        expect(not journal.authorize_start(), "recovery grant could be consumed twice")
        expect_rejected(journal, statement)
        expect(not journal.authorize_start() and journal.snapshot(PAIR, D("100")) == settled,
               "statement replay minted another grant or fill")
    final = {venue: assess(directory, db, venue, rows) for venue, rows in reports.items()}
    expect(all(result["ok"] for result in final.values()), "post-recovery drop-copy mismatch")
    expect(final[MAKER]["counts"]["identical_replays"] == 1 and
           sum(r["counts"]["journal_fills"] for r in final.values()) == 3,
           "resend or recovery changed execution count")
    bad_reports = deepcopy(reports[MAKER])
    bad_reports[3]["12"] = "0"
    tampered = assess(directory, db, MAKER, bad_reports)
    expect(tampered["errors"].get("fee_or_net_quantity_mismatch") == 1, "altered drop-copy fee accepted")
    return {"ok": True, "synthetic": True, "release_eligible": False, "environment": "offline_rehearsal",
            "crash_exit": child.exitcode, "initial_missing_local_fills": 1, "recovered_unique_fills": 3,
            "resume_grants_consumed": 1, "post_recovery_net_base": str(settled.net_position),
            "dropcopy": {k: v["counts"] for k, v in final.items()},
            "tampered_dropcopy_rejected": True, "tampered_statement_rejected": True,
            "replayed_statement_rejected": True}


def main():
    try:
        with TemporaryDirectory(prefix="pg-synthetic-gateway-") as tmp:
            result = rehearse(Path(tmp))
    except Exception as error:
        print(json.dumps({"ok": False, "synthetic": True, "release_eligible": False, "error": str(error)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
