import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from heldout_protocol import mask_row, open_session, session_guard, task_sets
from m6_report import class_intervals, failure, frontier
from m3_agent import conservative


class SealedStudy(TestCase):
    def test_single_open_and_documented_resume(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with session_guard(folder):
                first = open_session(folder, "abc")
                with self.assertRaises(OSError):
                    with session_guard(folder):
                        self.fail("Concurrent evaluator acquired the lock.")
            with self.assertRaises(ValueError):
                open_session(folder, "abc")
            with self.assertRaises(ValueError):
                open_session(folder, "changed", "crash")
            self.assertEqual(open_session(folder, "abc", "timeout during GitHub paging"), first)
            (folder / "completed.json").touch()
            with self.assertRaises(ValueError):
                open_session(folder, "abc", "rerun")
            events = [json.loads(s)["event"] for s in (folder / "heldout_log.jsonl").read_text().splitlines()]
            self.assertEqual(events, ["open", "resume"])

    def test_task_memberships_include_only_matched_negatives(self):
        sets = task_sets(
            {"label": ["r#1"], "files": ["r#2"], "duplicate": [{"positive": "r#3", "negative": "r#4"}]}
        )
        row = {"label_gold": "bug", "files_gold": ["m.py"], "duplicate_gold": 7}
        self.assertIsNone(mask_row("r#1", row, sets)["files_gold"])
        self.assertTrue(mask_row("r#1", row, sets)["duplicate_ambiguous"])
        self.assertIsNone(mask_row("r#2", row, sets)["label_gold"])
        self.assertEqual(mask_row("r#3", row, sets)["duplicate_gold"], 7)
        negative = mask_row("r#4", row, sets)
        self.assertFalse(negative["duplicate_ambiguous"])
        self.assertIsNone(negative["duplicate_gold"])

    def test_failure_categories_only_follow_observed_outcomes(self):
        row = {"duplicate_gold": 7, "label_gold": "bug", "files_gold": None, "duplicate_ambiguous": False}
        a = {"answer": conservative(), "trace": [], "budget_exhausted": False, "ungrounded": 0}
        b = {
            "answer": {**conservative(), "label": "bug", "duplicates": [{"issue": 7, "evidence": "issue#7"}]}
        }
        out = failure("repo#2", row, a, b)
        self.assertEqual(out["lost_on"], ["label", "duplicate"])
        self.assertEqual(set(out["observations"]), {"stop", "label", "retrieval"})
        self.assertIsNone(failure("repo#2", row, a, a))
        self.assertEqual(frontier([(0, 0), (1, 0), (2, 1), (1, 0.5), (2, 1)]), [(0, 0), (1, 0.5), (2, 1)])

    def test_rare_class_interval_and_ineligible_macro(self):
        q = class_intervals([("bug", "bug")], ["bug", "docs"], [], 1)
        self.assertIsNone(q["macro_f1"])
        self.assertEqual(q["classes"]["bug"]["precision"], [1, 1])
        self.assertIsNone(q["classes"]["docs"]["precision"])
