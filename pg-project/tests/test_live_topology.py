import unittest
from pathlib import Path
from types import SimpleNamespace

from pgmm.live_topology import state_directory, validate_pair, validate_session


class SessionIsolationTests(unittest.TestCase):
    def private(self, role, environment):
        driver = SimpleNamespace(name=f"internal_{role}", pg_execution_environment=environment,
                                 pg_confirm_cancel_quantity=lambda order: None,
                                 pg_confirm_no_open_orders=lambda pair: None)
        setattr(driver, {"maker": "pg_post_only_supported", "hedge": "pg_bounded_limit_supported"}[role], True)
        return driver

    def test_journals_and_operator_markers_have_separate_paths(self):
        root = Path("/state")
        self.assertEqual(state_directory(root, "live"), root)
        self.assertEqual(state_directory(root, "uat"), root / "pg-uat")
        with self.assertRaises(ValueError):
            state_directory(root, "unknown")

    def test_live_reference_and_two_private_uat_sessions(self):
        validate_pair("live", "binance", "kucoin")
        validate_pair("uat", "internal_maker", "internal_hedge")
        for name, role in (("binance", "maker"), ("kucoin", "hedge")):
            validate_session(SimpleNamespace(name=name), "live", role)
            validate_session(self.private(role, "uat"), "uat", role)

    def test_builtin_production_connector_in_either_uat_leg_is_rejected(self):
        for maker, hedge in (("binance", "internal_hedge"), ("internal_maker", "kucoin")):
            with self.subTest(maker=maker, hedge=hedge), self.assertRaises(ValueError):
                validate_pair("uat", maker, hedge)

    def test_private_driver_environment_mismatch_or_missing(self):
        driver = self.private("maker", "uat")
        with self.assertRaisesRegex(ValueError, "environment"):
            validate_session(driver, "live", "maker")
        del driver.pg_execution_environment
        with self.assertRaisesRegex(ValueError, "environment"):
            validate_session(driver, "uat", "maker")

    def test_unverified_hedge_order_or_cancel_semantics(self):
        driver = self.private("hedge", "uat")
        driver.pg_bounded_limit_supported = False
        with self.assertRaises(ValueError):
            validate_session(driver, "uat", "hedge")
        driver.pg_bounded_limit_supported = True
        driver.pg_confirm_cancel_quantity = None
        with self.assertRaises(ValueError):
            validate_session(driver, "uat", "hedge")
