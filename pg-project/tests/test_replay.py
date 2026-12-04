import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from importlib.resources import files
from io import StringIO
from pathlib import Path

from pgmm.oms import PaperOMS
from pgmm.replay import ReplayConfig, replay
from pgmm.tape import load_tape


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.config = ReplayConfig()
        with files("pgmm").joinpath("data/demo.jsonl").open(encoding="utf-8") as source:
            self.events = load_tape(source)

    def run_tape(self, events, config=None):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        observations = []
        summary = replay(events, directory, config or self.config, observations.append)
        self.assertEqual(summary["events"], len(events))
        self.assertEqual(len(observations), len(events))
        return summary, observations, directory

    def test_demo_routes_short_inventory_across_two_venues(self):
        summary, steps, _ = self.run_tape(self.events)
        plans = [s["hedge_decision"] for s in steps if s.get("hedge_decision")]
        split = next(plan for plan in plans if len(plan["orders"]) == 2)
        east, west = split["orders"]
        self.assertEqual((east["venue"], west["venue"]), ("paper-east", "paper-west"))
        self.assertEqual({o["side"] for o in split["orders"]}, {"buy"})
        self.assertEqual(east["qty"], D("0.04"))
        self.assertGreater(west["qty"], 0)
        self.assertGreater(west["expected_unit_price"], east["expected_unit_price"])
        self.assertLess(summary["snapshot"]["maker_position"], 0)
        self.assertGreater(summary["snapshot"]["hedge_position"], 0)
        self.assertTrue(summary["reconciliation"]["ok"])

    def test_demo_sequence_gap_cancels_and_fresh_snapshot_restores(self):
        _, steps, _ = self.run_tape(self.events)
        before, gap, waiting, recovered = steps[6:10]
        self.assertGreater(before["open_orders"], 0)
        for step in (gap, waiting):
            self.assertFalse(step["book_fresh"])
            self.assertEqual(step["open_orders"], 0)
        self.assertTrue(recovered["book_fresh"])
        self.assertGreater(recovered["open_orders"], 0)

    def test_expired_snapshot_cancels_before_crossing_print(self):
        opening = self.events[0]
        stale_trade = {**self.events[3], "ts": opening["ts"] + self.config.quotes.max_age_ms + 1}
        summary, steps, _ = self.run_tape([opening, stale_trade])
        self.assertGreater(steps[0]["open_orders"], 0)
        self.assertFalse(steps[-1]["book_fresh"])
        self.assertEqual(steps[-1]["open_orders"], 0)
        self.assertEqual(summary["counts"].get("maker_fills", 0), 0)

    def test_loss_latch_survives_mark_recovery_and_next_trade(self):
        # The demo's buyer leaves a short maker position. A price jump marks it
        # beyond the loss budget, then the midpoint returns to the opening level.
        shock = load_tape(StringIO(
            '{"type":"book","ts":1300,"seq":51,"bids":[["199.9","4"]],"asks":[["200.1","4"]]}\n'
            '{"type":"book","ts":1400,"seq":52,"bids":[["99.9","4"]],"asks":[["100.1","4"]]}'
        ))
        events = [self.events[0], self.events[3], *shock, self.events[4]]
        summary, steps, directory = self.run_tape(events, ReplayConfig(loss_limit=D("1")))
        self.assertFalse(steps[1]["halted"])
        self.assertLessEqual(steps[2]["net_pnl"], D(-1))
        self.assertGreater(steps[3]["net_pnl"], D(0))
        self.assertTrue(all(s["halted"] and s["open_orders"] == 0 for s in steps[2:]))
        self.assertTrue(summary["loss_halt"])
        with closing(PaperOMS(directory / "orders.sqlite")) as recovered:
            self.assertEqual(len(recovered.fills(self.events[4]["id"])), 0)

    def test_shutdown_persists_cancellation_and_pnl_reconciles_both_ways(self):
        summary, steps, directory = self.run_tape(self.events)
        self.assertGreater(steps[-1]["open_orders"], 0)
        self.assertEqual(summary["open_orders_at_shutdown"], 0)
        with closing(PaperOMS(directory / "orders.sqlite")) as recovered:
            self.assertEqual(recovered.active_orders(), [])
        snap = summary["snapshot"]
        net = (snap["maker_spread"] + snap["hedge_execution"] + snap["inventory_pnl"]
               + snap["funding"] + snap["service_income"] - snap["fees"]
               - snap["borrowing"] - snap["operating"])
        self.assertEqual(snap["net_pnl"], net)
        self.assertEqual(net, snap["cash"] + snap["net_position"] * snap["mark"])
        self.assertEqual(summary["performance"]["net_pnl"], net)
        self.assertEqual(summary["performance"]["duration_ms"], self.events[-1]["ts"] - self.events[0]["ts"])

    def test_fresh_replays_are_deterministic(self):
        first_summary, first_timeline, _ = self.run_tape(self.events)
        second_summary, second_timeline, _ = self.run_tape(self.events)
        self.assertEqual(first_timeline, second_timeline)
        self.assertEqual(first_summary, second_summary)

    def test_direct_api_rejects_existing_state_without_writing_new_events(self):
        _, _, directory = self.run_tape(self.events)
        with closing(PaperOMS(directory / "orders.sqlite")) as oms:
            before = oms.fills()
        timeline = []
        with self.assertRaises(FileExistsError):
            replay(self.events, directory, self.config, timeline.append)
        self.assertEqual(timeline, [])
        with closing(PaperOMS(directory / "orders.sqlite")) as oms:
            self.assertEqual(oms.fills(), before)

    def test_quote_interval_preserves_priority_until_crossing_or_fill(self):
        events = load_tape(StringIO(
            '{"type":"book","ts":1000,"seq":1,"bids":[["99.9","2"]],"asks":[["100.1","2"]]}\n'
            '{"type":"book","ts":1050,"seq":2,"bids":[["99.92","2"]],"asks":[["100.12","2"]]}\n'
            '{"type":"book","ts":1100,"seq":3,"bids":[["100.9","2"]],"asks":[["101.1","2"]]}\n'
            '{"type":"trade","ts":1150,"cohort":"A","id":"consume","side":"buy","price":"102","qty":"0.1"}\n'
            '{"type":"book","ts":1200,"seq":4,"bids":[["100.92","2"]],"asks":[["101.12","2"]]}\n'
            '{"type":"clock","ts":1400}'
        ))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        orders = {}

        def observe(step):
            with closing(PaperOMS(directory / "orders.sqlite")) as reader:
                orders[step["ts"]] = reader.active_orders()

        replay(events, directory, self.config, observe)
        self.assertEqual(orders[1000], orders[1050])
        self.assertTrue(all(o.price > D("100.9") for o in orders[1100] if o.side == "sell"))
        self.assertTrue(any(o.created_ms == 1100 for o in orders[1100]))
        self.assertTrue(any(o.side == "sell" and o.created_ms == 1150 for o in orders[1150]))
        self.assertEqual(orders[1150], orders[1200])
        self.assertTrue(any(o.created_ms == 1400 for o in orders[1400]))

    def test_realized_volatility_trace_warms_up_and_resets_on_sequence_gap(self):
        events = load_tape(StringIO(
            '{"type":"book","ts":0,"seq":1,"bids":[["99","2"]],"asks":[["101","2"]]}\n'
            '{"type":"book","ts":1000,"seq":2,"bids":[["102","2"]],"asks":[["104","2"]]}\n'
            '{"type":"book","ts":2000,"seq":3,"bids":[["105","2"]],"asks":[["107","2"]]}\n'
            '{"type":"delta","ts":2100,"seq":5,"bids":[],"asks":[]}\n'
            '{"type":"book","ts":2200,"seq":6,"bids":[["105","2"]],"asks":[["107","2"]]}'
        ))
        config = ReplayConfig(volatility_window_ms=3000)
        _, steps, _ = self.run_tape(events, config)
        fallback = config.quotes.volatility
        self.assertEqual([s["volatility"] for s in steps], [fallback, fallback, D(3), fallback, fallback])
