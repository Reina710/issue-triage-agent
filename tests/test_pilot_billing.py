import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m1_probe import load
from pilot_billing import measured_cny


class MeteredPrice(unittest.TestCase):
    def test_cache_discount_only_applies_to_observed_cached_input(self):
        model = load(ROOT / "configs/experiment.json")["model"]
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 500},
        }
        self.assertEqual(measured_cny(usage, model), Decimal("0.0002"))
        with self.assertRaises(ValueError):
            measured_cny({**usage, "prompt_tokens": 100}, model)
