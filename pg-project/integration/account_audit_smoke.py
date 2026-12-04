"""Test the running account-audit gate inside the offline Hummingbot image.

Account statements below are independent fixtures derived from observed wire
orders and exchange-side quantities. They are never generated from the PG ledger.
"""

import asyncio
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch
from urllib.parse import urlsplit

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.core.data_type.in_flight_order import TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from pgmm.live_health import read_health

from live_smoke import (
    D, PAIR, ConnectionsFactory, HummingbotLogger, KucoinExchange, MarketsRecorder,
    RESTConnection, Response, complete, load_strategy, provision, settle, tick,
)
from private_gateway_smoke import GatewayTransport, SyntheticPrivateMaker, stream_match


class AuditTransport(GatewayTransport):
    def __init__(self):
        super().__init__()
        self.allow_ack = asyncio.Event()
        self.allow_ack.set()
        self.dispatched = []
        self.early_cancels = []

    async def call(self, request):
        url = urlsplit(request.url)
        if url.hostname == "api.binance.com" and url.path.endswith("/order"):
            if request.method.name == "POST":
                self.dispatched.append(request.data["newClientOrderId"])
                await self.allow_ack.wait()
            if request.method.name == "DELETE" and not self.allow_ack.is_set():
                self.early_cancels.append(request.params["origClientOrderId"])
                return Response({"code": -2011, "msg": "Unknown order sent."}, 400)
        return await super().call(request)


class RunningAccountAudit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter, self.settings = load_strategy()
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.registry = AllConnectorSettings.get_connector_settings()
        self.enterContext(patch.dict(self.registry, {"synthetic_private": self.registry["binance"]}))
        self.enterContext(patch.object(self.adapter, "data_path", return_value=self.directory))
        self.enterContext(patch.object(MarketsRecorder, "get_instance"))
        self.enterContext(patch.object(HummingbotLogger, "is_testing_mode", return_value=True))
        for venue in (SyntheticPrivateMaker, KucoinExchange):
            self.enterContext(patch.object(venue, "ready", new_callable=PropertyMock, return_value=True))
        self.now = int(time.time())
        self.enterContext(patch.object(time, "time_ns", side_effect=lambda: self.now * 1_000_000_000))
        self.strategy = None
        evidence = Path(self.enterContext(TemporaryDirectory()))
        self.file = evidence / "independent-account.json"
        self.enterContext(patch.object(self.adapter, "EVIDENCE_DIR", evidence))

    async def boot(self):
        if self.strategy is not None:
            await self.shutdown()
        self.maker = SyntheticPrivateMaker()
        self.hedge = KucoinExchange("fixture", "fixture", "fixture", trading_pairs=[PAIR])
        provision(self.maker, "ETHUSDT")
        provision(self.hedge, PAIR)
        self.wire = AuditTransport()
        self.enterContext(patch.object(RESTConnection, "call", new=self.wire.call))
        cfg = self.adapter.PGLiveConfig(**dict(
            self.settings, enabled=True, maker_connector=self.maker.name, account_audit_required=True,
            account_snapshot_file=self.file.name, account_snapshot_max_age_seconds=10,
            account_snapshot_settlement_grace_seconds=0,
            maker_subaccount="maker-a", hedge_subaccount="hedge-b",
        ))
        self.strategy = self.adapter.PGLiveMM({self.maker.name: self.maker, "kucoin": self.hedge}, cfg)
        self.assertTrue(cfg.account_audit_required)

    async def shutdown(self):
        tasks = list(self.strategy._terminal_tasks.values())
        audit_task = getattr(self.strategy._audit, "task", None)
        if audit_task is not None:
            tasks.append(audit_task)
        for name in ("_startup_task", "listen_to_executor_actions_task"):
            task = getattr(self.strategy, name, None)
            if task is not None:
                tasks.append(task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.strategy._health.close()
        self.strategy._journal.close()
        self.strategy = None
        self.assertFalse(self.wire.unexpected)

    async def asyncTearDown(self):
        if self.strategy is not None:
            await self.shutdown()
        await ConnectionsFactory().close()

    async def advance(self, seconds=1):
        self.now += seconds
        # The book tick and native exchange callbacks stay on the strategy loop.
        # Await the actual background audit (which may read SQLite on a worker).
        for _ in range(3):
            tick(self.strategy, self.now, update_books=True)
            await settle()
            task = getattr(self.strategy._audit, "task", None)
            if task is not None:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            await settle()

    def statement(self, *, cutoff=None, maker=("0", "0"), hedge=("0", "0")):
        cutoff = self.now * 1000 if cutoff is None else cutoff
        accounts = []
        for role, venue, account, balances in (
            ("maker", "synthetic_private", "maker-a", maker), ("hedge", "kucoin", "hedge-b", hedge),
        ):
            accounts.append({"role": role, "venue": venue, "subaccount": account, "cutoff_ms": cutoff,
                             "base_delta": str(balances[0]), "quote_cash_delta": str(balances[1])})
        return {"reference": f"statement-{cutoff}", "source": "fixture_accounting_feed",
                "symbol": PAIR, "cutoff_ms": cutoff, "accounts": accounts}

    def publish(self, statement):
        pending = self.file.with_suffix(".tmp")
        pending.write_text(json.dumps(statement), encoding="utf-8")
        pending.replace(self.file)

    async def admit(self):
        self.publish(self.statement())
        await self.advance()
        self.assertFalse(self.strategy._journal.halt_reason())
        self.assertEqual(len(self.wire.maker), 2)
        self.assertFalse(self.wire.hedge)
        self.maker.terminal_matches = {row["newClientOrderId"]: D(0) for row in self.wire.maker}

    async def test_new_valid_statement_before_every_tick_preserves_queue_priority(self):
        await self.boot()
        await self.advance()
        initial = None
        for sample in range(5):
            self.now += 1
            self.publish(self.statement())
            # Only one clock tick per publication. A matched account verdict
            # must wake the strategy without waiting for a tick on the old file.
            tick(self.strategy, self.now, update_books=True)
            await settle()
            task = self.strategy._audit.task
            if task is not None:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            await settle()
            ids = set(self.maker.in_flight_orders)
            if sample == 0 and not ids:
                continue  # A connector requires two observations to establish book freshness.
            self.assertEqual(len(ids), 2, f"fresh publication {sample + 1} starved quote admission")
            if initial is None:
                initial = ids
            self.assertEqual(ids, initial)
            self.assertEqual(read_health(self.strategy._health.path)["audit_cutoff_ms"], self.now * 1000)
        self.assertEqual(len(self.wire.maker), 2)
        self.assertFalse(self.wire.cancels)

    async def test_missing_stale_then_fresh_reopens_two_quotes(self):
        await self.boot()
        await self.advance()
        self.assertFalse(self.wire.maker or self.wire.hedge)
        self.assertEqual(read_health(self.strategy._health.path)["state"], "account_audit_waiting")
        await self.admit()
        health = read_health(self.strategy._health.path)
        self.assertEqual((health["state"], health["account_audit"]), ("healthy", "matched"))
        first_ids = {row["newClientOrderId"] for row in self.wire.maker}
        await self.advance(11)
        self.assertEqual(set(self.wire.cancels), first_ids)
        self.assertFalse(self.strategy._journal.active_orders())
        self.assertFalse(self.strategy._journal.halt_reason())
        self.assertEqual(read_health(self.strategy._health.path)["state"], "account_audit_waiting")
        self.assertEqual(len(self.wire.maker), 2)
        self.publish(self.statement())
        await self.advance()
        self.assertEqual(len(self.wire.maker), 4)
        self.assertTrue(first_ids.isdisjoint(row["newClientOrderId"] for row in self.wire.maker[2:]))

    async def test_missing_evidence_with_exposure_defers_hedge_until_account_matches(self):
        await self.boot()
        await self.admit()
        await self.advance()
        self.file.unlink()
        sell, = [row for row in self.wire.maker if row["side"] == "SELL"]
        quantity, price = D(sell["quantity"]), D(sell["price"])
        self.maker.terminal_matches[sell["newClientOrderId"]] = quantity
        await complete(self.maker, sell["newClientOrderId"], self.now, "sell-during-outage")
        await self.advance()
        self.assertEqual(len(self.wire.maker), 2)
        self.assertFalse(self.wire.hedge)
        self.assertFalse(self.strategy._journal.active_orders())
        self.assertEqual(D(read_health(self.strategy._health.path)["net_exposure"]), -quantity)
        self.publish(self.statement(maker=(-quantity, quantity * price)))
        await self.advance()
        self.assertEqual([(row["side"], D(row["size"])) for row in self.wire.hedge], [("buy", quantity)])
        self.assertFalse(self.strategy._journal.halt_reason())

    async def test_pending_creates_are_withdrawn_after_ack_on_missing_evidence(self):
        await self.boot()
        self.wire.allow_ack.clear()
        self.publish(self.statement())
        await self.advance()
        self.assertEqual(len(set(self.wire.dispatched)), 2)
        self.assertFalse(self.wire.maker)
        self.file.unlink()
        self.maker.terminal_matches = {cid: D(0) for cid in self.wire.dispatched}
        await self.advance()
        self.wire.allow_ack.set()
        await settle()
        await self.advance()
        self.assertEqual(set(self.wire.cancels), set(self.wire.dispatched),
                         "a cancel attempted before creation was acknowledged cannot prove withdrawal")
        self.assertEqual(len(self.wire.dispatched), 2)
        self.assertFalse(self.strategy._journal.active_orders())
        self.assertFalse(self.wire.hedge)

    async def test_balanced_offsets_on_wrong_accounts_halt_and_survive_restart(self):
        await self.boot()
        await self.admit()
        self.publish(self.statement(maker=("0.02", "-40"), hedge=("-0.02", "40")))
        await self.advance()
        reason = self.strategy._journal.halt_reason()
        self.assertTrue(reason, "cross-account offset masked a balance mismatch")
        self.assertEqual(read_health(self.strategy._health.path)["state"], "halted")
        self.assertEqual(read_health(self.strategy._health.path)["account_audit"], "mismatch")
        self.assertEqual(len(self.wire.maker), 2)
        self.assertEqual(len(set(self.wire.cancels)), 2)
        self.assertFalse(self.strategy._journal.active_orders())
        self.publish(self.statement())
        await self.boot()
        await self.advance()
        self.assertEqual(self.strategy._journal.halt_reason(), reason)
        self.assertFalse(self.wire.maker or self.wire.hedge)

    async def test_wrong_subaccount_and_pair(self):
        for key in ("subaccount", "symbol"):
            with self.subTest(key=key), TemporaryDirectory() as tmp:
                # Independent journal for each sticky scope fault.
                self.directory = Path(tmp)
                with patch.object(self.adapter, "data_path", return_value=self.directory):
                    await self.boot()
                    report = self.statement()
                    if key == "subaccount":
                        report["accounts"][1][key] = "different-account"
                    else:
                        report[key] = "BTC-USDT"
                    self.publish(report)
                    await self.advance()
                    self.assertTrue(self.strategy._journal.halt_reason())
                    self.assertFalse(self.wire.maker or self.wire.hedge)
                    await self.shutdown()

    async def test_late_native_fill_invalidates_unchanged_statement_at_exchange_cutoff(self):
        await self.boot()
        await self.admit()
        await self.advance(2)
        sell, = [row for row in self.wire.maker if row["side"] == "SELL"]
        cid = sell["newClientOrderId"]
        qty = D(".003")
        self.maker.terminal_matches[cid] = qty
        self.publish(self.statement())  # The independent statement is flat at cutoff T.
        cutoff = self.now
        await self.advance(1)
        self.assertFalse(self.strategy._journal.halt_reason())
        posted_before_late_fill = len(self.wire.maker)
        native = self.maker._order_tracker.all_fillable_orders[cid]
        # The authenticated trade says T-1 while the native connector callback clock is T+1.
        update = TradeUpdate(
            trade_id="delayed-venue-fill", client_order_id=cid, exchange_order_id=native.exchange_order_id,
            trading_pair=PAIR, fill_timestamp=cutoff - 1, fill_price=native.price, fill_base_amount=qty,
            fill_quote_amount=native.price * qty, fee=AddedToCostTradeFee(),
        )
        self.maker._order_tracker.process_trade_update(update)
        self.maker.terminal_matches[cid] = qty
        await self.advance()
        self.assertTrue(self.strategy._journal.halt_reason(), "late fill failed to invalidate flat cutoff")
        self.assertEqual(self.strategy._audit.state, "mismatch")
        self.assertEqual(len(self.wire.maker), posted_before_late_fill)
        self.assertFalse(self.wire.hedge)
        self.assertFalse(self.strategy._journal.active_orders())

    async def test_third_asset_fee_missing_conversion_blocks_new_risk(self):
        await self.boot()
        await self.admit()
        report = self.statement()
        report["accounts"][0]["unconverted_fees"] = {"BNB": "0.001"}
        self.publish(report)
        await self.advance()
        self.assertTrue(self.strategy._journal.halt_reason())
        self.assertEqual(len(self.wire.maker), 2)
        self.assertEqual(len(set(self.wire.cancels)), 2)

    async def test_nonzero_cash_base_and_fee_at_venue_cutoff(self):
        await self.boot()
        await self.admit()
        sell, = [row for row in self.wire.maker if row["side"] == "SELL"]
        qty, maker_price = D(sell["quantity"]), D(sell["price"])
        # Keep exchange matches strictly later than the initial flat statement.
        await self.advance()
        quote_fee = D(".0007")
        stream_match(self.maker, sell["newClientOrderId"], qty, "external-maker-match",
                     fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", quote_fee)]))
        self.maker.terminal_matches[sell["newClientOrderId"]] = qty
        self.publish(self.statement(maker=(-qty, qty * maker_price - quote_fee)))
        await self.advance()
        self.assertEqual(len(self.wire.hedge), 1, self.strategy._journal.halt_reason())
        child = self.wire.hedge[0]
        self.assertEqual(D(child["size"]), qty)
        self.assertEqual(child["side"], "buy")
        await complete(self.hedge, child["clientOid"], self.now, "external-hedge-match")
        expected_maker = (-qty, qty * maker_price - quote_fee)
        expected_hedge = (qty, -qty * D(child["price"]))
        self.publish(self.statement(maker=expected_maker, hedge=expected_hedge))
        await self.advance()
        self.assertFalse(self.strategy._journal.halt_reason())
        self.assertEqual(len(self.wire.hedge), 1)
        self.assertEqual(len(self.wire.maker), 4)
        # A quote-currency statement omitting the documented fee must stop the worker.
        self.publish(self.statement(maker=(-qty, qty * maker_price), hedge=expected_hedge))
        self.maker.terminal_matches.update({r["newClientOrderId"]: D(0) for r in self.wire.maker[2:]})
        await self.advance()
        self.assertTrue(self.strategy._journal.halt_reason())
        self.assertEqual(len(self.wire.maker), 4)
        self.assertFalse(self.strategy._journal.active_orders())


if __name__ == "__main__":
    unittest.main(verbosity=2)
