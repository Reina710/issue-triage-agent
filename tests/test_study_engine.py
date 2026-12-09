import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m3_bailian import BudgetLimit
from study_engine import StudyClient, StudyHalted, run_jobs, study_lock


class StudyControls(unittest.TestCase):
    def test_read_or_verify_existing_contract(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            one = study_lock(p, {"snapshot": "one"})
            self.assertEqual(one, study_lock(p, {"snapshot": "one"}))
            with self.assertRaises(ValueError):
                study_lock(p, {"snapshot": "two"})

    def test_spend_cap_stops_batch_instead_of_scoring_an_unpaid_default(self):
        class Provider:
            def call(self, *args):
                raise BudgetLimit()

        stop = Event()
        client = StudyClient(Provider(), stop)
        with self.assertRaises(StudyHalted):
            client.call()
        self.assertTrue(stop.is_set())
        with patch("study_engine.one_case", side_effect=AssertionError("unexpected case")):
            self.assertEqual(run_jobs([tuple(range(6))], 2, stop), 0)
