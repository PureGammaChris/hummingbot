"""Offline two-private-session UAT topology check in the pinned Hummingbot runtime."""

import asyncio
import os
import runpy
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, PropertyMock, patch

import yaml

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.exchange.kucoin.kucoin_exchange import KucoinExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.logger.logger import HummingbotLogger

from live_smoke import PAIR, load_strategy
from private_gateway_smoke import SyntheticPrivateMaker


class PrivateUatMaker(SyntheticPrivateMaker):
    pg_execution_environment = "uat"

    @property
    def name(self):
        return "fixture_uat_maker"


class PrivateUatHedge(KucoinExchange):
    pg_execution_environment = "uat"
    pg_bounded_limit_supported = True

    @property
    def name(self):
        return "fixture_uat_hedge"

    def __init__(self):
        super().__init__("", "", "", trading_pairs=[PAIR])
        self.startup_probes = []

    async def pg_confirm_no_open_orders(self, pair):
        self.startup_probes.append(pair)
        return True

    async def pg_confirm_cancel_quantity(self, order):
        raise AssertionError("startup topology check never submits an order")


class UatTopologyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter, self.settings = load_strategy()
        self.resources = self.enterContext(ExitStack())
        registry = AllConnectorSettings.get_connector_settings()
        self.resources.enter_context(patch.dict(registry, {"fixture_uat_maker": registry["binance"],
                                                           "fixture_uat_hedge": registry["kucoin"]}))
        self.directory = Path(self.resources.enter_context(TemporaryDirectory()))
        self.data_path = self.resources.enter_context(patch.object(self.adapter, "data_path", return_value=self.directory))
        self.resources.enter_context(patch.object(MarketsRecorder, "get_instance"))
        self.resources.enter_context(patch.object(HummingbotLogger, "is_testing_mode", return_value=True))
        self.wire = AsyncMock(side_effect=AssertionError("topology preflight attempted REST"))
        self.resources.enter_context(patch.object(RESTConnection, "call", self.wire))

    def config(self, maker, hedge):
        return self.adapter.PGLiveConfig(**(self.settings | {"execution_environment": "uat", "enabled": True,
                                                             "maker_connector": maker, "hedge_connector": hedge}))

    async def test_paired_private_uat_only_queries_the_two_synthetic_accounts(self):
        maker, hedge = PrivateUatMaker(), PrivateUatHedge()
        # Simulate already authenticated UAT sessions without opening network streams.
        for venue in (maker, hedge):
            self.resources.enter_context(patch.object(type(venue), "ready", new_callable=PropertyMock, return_value=True))
        config = self.config(maker.name, hedge.name)
        strategy = self.adapter.PGLiveMM({maker.name: maker, hedge.name: hedge}, config)
        try:
            await strategy._startup_check()
            self.assertTrue(strategy._startup_clear, strategy._fault)
            self.assertEqual(maker.startup_probes, [PAIR])
            self.assertEqual(hedge.startup_probes, [PAIR])
            self.assertFalse(strategy._journal.active_orders())
            self.assertTrue(strategy._db_path.is_file())
        finally:
            strategy.listen_to_executor_actions_task.cancel()
            await asyncio.gather(strategy.listen_to_executor_actions_task, return_exceptions=True)
            strategy._health.close()
            strategy._journal.close()
        self.wire.assert_not_awaited()

    def test_compose_entrypoint_rejects_environment_before_reading_credentials(self):
        root = Path(__file__).resolve().parents[2]
        entry = root / "pg-project/ops/start_worker.py"
        config_path = Path("/home/hummingbot/conf/scripts/pg_live_mm.yml")
        config_text = yaml.safe_dump(self.settings | {"execution_environment": "live", "enabled": True})
        reads = []

        def read_config(path, *args, **kwargs):
            reads.append(path)
            self.assertEqual(path, config_path, "entrypoint accessed a credential before environment validation")
            return config_text

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"PG_EXECUTION_ENVIRONMENT": "uat"}))
            stack.enter_context(patch.dict(sys.modules, {"scripts.pg_live_mm": self.adapter}))
            stack.enter_context(patch.object(sys, "argv", [str(entry)]))
            stack.enter_context(patch.object(Path, "read_text", read_config))
            stack.enter_context(patch.object(os, "chdir"))
            launch = stack.enter_context(patch.object(os, "execv"))
            with self.assertRaisesRegex(SystemExit, "does not match the deployment environment"):
                runpy.run_path(str(entry), run_name="__main__")
            launch.assert_not_called()
        self.assertEqual(reads, [config_path])
        self.wire.assert_not_awaited()

    async def test_uat_rejects_production_reference_hedge(self):
        with self.assertRaisesRegex(ValueError, "kucoin.*only as a live hedge"):
            self.config("fixture_uat_maker", "kucoin")
        self.data_path.assert_not_called()
        self.wire.assert_not_awaited()

    async def test_effective_live_session_on_either_private_leg_is_rejected_before_journal(self):
        for role in ("maker", "hedge"):
            with self.subTest(role=role):
                maker, hedge = PrivateUatMaker(), PrivateUatHedge()
                driver = maker if role == "maker" else hedge
                driver.pg_execution_environment = "live"
                config = self.config(maker.name, hedge.name)
                with self.assertRaisesRegex(ValueError, "private session environment does not match uat"):
                    self.adapter.PGLiveMM({maker.name: maker, hedge.name: hedge}, config)
        self.data_path.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])
        self.wire.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
