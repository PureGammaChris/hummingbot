import io
import json
import unittest
from decimal import Decimal as D

from pgmm.tape import load_tape


def tape(*rows):
    return load_tape(io.StringIO("\n".join(json.dumps(row) for row in rows)))


class TapeTests(unittest.TestCase):
    trade = {"type": "trade", "id": "x", "cohort": "flow-a", "ts": 5, "side": "buy",
             "price": "12.01", "qty": 1}
    book = {"type": "book", "ts": 5, "seq": 100, "asks": [[12, 1]], "bids": [[11, 3]]}
    venue = {"type": "venue", "ts": 5, "name": "external", "bid": 11, "ask": 12,
             "bid_depth": 0, "ask_depth": 2, "fee_bps": "-0.01"}

    def test_all_types_and_exact_decimal_parsing(self):
        delta = dict(self.book, type="delta", seq=110, bids=[[11, 0]], asks=[])
        rows = tape(self.book, delta, self.trade, self.venue, {"type": "clock", "ts": 5})
        self.assertEqual(rows[0]["asks"], ((D("12"), D("1")),))
        self.assertEqual(rows[1]["bids"], ((D("11"), D("0")),))
        self.assertEqual(rows[2]["price"], D("12.01"))
        self.assertEqual(rows[3]["fee_bps"], D("-0.01"))
        literal = json.dumps(self.trade).replace('"12.01"', '12.123456789123456789123')
        row, = load_tape(io.StringIO("\n" + literal + "\n"))
        self.assertEqual(row["price"], D("12.123456789123456789123"))

    def test_late_duplicate_trade_is_skipped_and_conflict_is_rejected(self):
        clock = {"type": "clock", "ts": 7}
        self.assertEqual(len(tape(self.trade, clock, dict(self.trade, price=12.01))), 2)
        with self.assertRaisesRegex(ValueError, "line 3.*conflicting trade"):
            tape(self.trade, clock, dict(self.trade, qty=2))
        with self.assertRaisesRegex(ValueError, "line 2.*out-of-order"):
            tape(clock, self.trade)

    def test_optional_venue_fields_and_validation(self):
        options = {"impact_bps": "3.14", "qty_step": "0.01", "min_notional": "1.5",
                   "buy_capacity": 0, "sell_capacity": 4, "available": False}
        row, = tape(dict(self.venue, **options))
        self.assertIs(row["available"], False)
        self.assertEqual(row["impact_bps"], D("3.14"))
        self.assertEqual(row["buy_capacity"], D(0))
        for key, value in (
            ("qty_step", 0), ("available", 1), ("impact_bps", -1), ("impact_bps", 10001),
            ("min_notional", -1), ("buy_capacity", None), ("sell_capacity", -2),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "line 1"):
                tape(dict(self.venue, **{key: value}))

    def test_invalid_inputs_report_line(self):
        invalid = [
            dict(self.book, bids=[[11, 1], ["11.0", 3]]), dict(self.book, asks=[[3, -1]]),
            dict(self.book, asks=[[1]]), dict(self.book, seq=True), dict(self.trade, qty=0),
            dict(self.trade, price="NaN"), dict(self.trade, qty="1e100000000000"),
            dict(self.trade, side="bid"), dict(self.trade, cohort=""), dict(self.trade, ts=1.5),
            dict(self.venue, fee_bps=10000), dict(self.venue, bid=13), {},
            {"type": "clock", "ts": 2, "extra": 3}, [1, 2], dict(self.book, type="tick"),
        ]
        for row in invalid:
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "line 2"):
                tape({"type": "clock", "ts": 0}, row)
        with self.assertRaisesRegex(ValueError, "line 1.*repeated field"):
            load_tape(io.StringIO('{"type":"clock","ts":0,"ts":1}'))
