from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from dev_metrics import score


class DevMetrics(unittest.TestCase):
    def test_rare_class_absent_human_audit_and_ambiguous_duplicate(self):
        values = []
        for i, label in enumerate(("bug", "bug", "docs")):
            record = {"label_gold": label, "duplicate_gold": 8 if i == 0 else None,
                      "duplicate_ambiguous": i == 2, "files_gold": ["src/foo.py"] if i == 0 else []}
            answer = {"label": "bug", "duplicates": [{"issue": 7}, {"issue": 8}], "files": [], "needs_info": True}
            result = {"answer": answer, "elapsed_seconds": 0.1, "rounds": 0, "cny_ceiling": 0.0,
                      "budget_exhausted": False, "ungrounded": 0}
            values.append((str(i), record, result))
        metrics = score(values, ["bug", "docs"], 2, "fixed")
        self.assertEqual(metrics["label"]["macro_f1"], 0.8)
        self.assertFalse(metrics["label"]["classes"]["docs"]["in_macro"])
        self.assertEqual((metrics["mrr_at_5"], metrics["duplicate_recall_at_5"]["rate"]), (0.5, 1.0))
        self.assertEqual(metrics["duplicate_false_positive_rate"]["n"], 1)
        self.assertIsNone(metrics["needs_info_agreement"]["rate"])
        self.assertEqual((metrics["file_hit_at_5"]["n"], metrics["file_hit_at_5"]["rate"]), (1, 0))
