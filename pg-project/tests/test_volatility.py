import unittest
from decimal import Decimal as D

from pgmm.volatility import RollingVolatility


class RollingVolatilityTests(unittest.TestCase):
    def test_realized_variance_uses_actual_elapsed_seconds(self):
        vol = RollingVolatility(5000)
        for ts, price in [(500, "100"), (1500, "103")]:
            vol.observe(ts, D(price))
            self.assertIsNone(vol.estimate())
        vol.observe(4500, D("107"))
        # (3² + 4²) / 4 seconds.
        self.assertEqual(vol.estimate(), D("2.5"))

    def test_same_time_overwrites_observation_without_extra_variation(self):
        vol = RollingVolatility(3000)
        vol.observe(0, D(100))
        vol.observe(1000, D(130))
        vol.observe(1000, D(103))
        self.assertIsNone(vol.estimate())
        vol.observe(2000, D(100))
        self.assertEqual(vol.estimate(), D(3))
        vol.observe(2000, D(106))
        self.assertEqual(vol.estimate(), D(3))

    def test_window_expires_whole_increments_and_recovers_after_pause(self):
        vol = RollingVolatility(2000)
        for ts, price in [(0, 150), (1000, 101), (2000, 102), (3000, 103)]:
            vol.observe(ts, D(price))
        self.assertEqual(vol.estimate(), D(1))
        vol.observe(10000, D(300))
        self.assertIsNone(vol.estimate())
        vol.observe(11000, D(300))
        vol.observe(12000, D(300))
        self.assertEqual(vol.estimate(), D(0))

    def test_validation_does_not_mutate_valid_prefix(self):
        with self.assertRaises(ValueError):
            RollingVolatility(0)
        vol = RollingVolatility(2000)
        for ts in (0, 1000, 2000):
            vol.observe(ts, D(100))
        for ts, price in [(100, D(1)), (3000, D("NaN")), (3000, D(0))]:
            with self.assertRaises(ValueError):
                vol.observe(ts, price)
        self.assertEqual(vol.estimate(), 0)
