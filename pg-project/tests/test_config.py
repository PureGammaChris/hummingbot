import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from pgmm.config import load_config
from pgmm.replay import ReplayConfig


class ReplayConfigTests(unittest.TestCase):
    def load(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.toml"
            path.write_text(source, encoding="utf-8")
            return load_config(path)

    def test_documented_configuration_loads_with_builtin_parameters(self):
        sample = Path(__file__).resolve().parents[1] / "examples/paper.toml"
        self.assertEqual(load_config(sample), ReplayConfig())

    def test_partial_overrides_inherit_replay_specific_defaults(self):
        cfg = self.load('[quotes]\ngamma=0.12345678901234567890123456789\n'
                        '[session]\nmaker_fee_bps="-0.60"\nallocated_capital=5000')
        self.assertEqual(cfg.quotes.gamma, Decimal("0.12345678901234567890123456789"))
        self.assertEqual(cfg.maker_fee_bps, Decimal("-0.60"))
        self.assertEqual(cfg.allocated_capital, Decimal("5000"))
        self.assertEqual(cfg.hedge, ReplayConfig().hedge)

    def test_unknown_sections_and_keys(self):
        for source in ('[strategy]', '[session]\nquotes={}', '[quotes]\nlevles=1'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.load(source)

    def test_reject_invalid_types_and_values(self):
        for source in (
            'hedge=2', '[hedge]\nmax_wait_ms=false', '[quotes]\nlevels=1.0',
            '[session]\nsymbol="  "', '[session]\nmaker_fee_bps=inf',
            '[session]\nmaker_fee_bps="-10000"', '[session]\nmaker_fee_bps=true',
            '[session]\nflow_window_ms=0', '[quotes]\nmax_age_ms=-1',
            '[hedge]\nmax_book_age_ms=-1', '[quotes]\nvolatility="bad"',
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.load(source)
