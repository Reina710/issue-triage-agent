import json
from pathlib import Path
import sys
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from heldout_protocol import mask_row, open_session, session_guard, task_sets
import heldout_protocol
from m1_github import write_json
from m3_pilot import checksum
from m6_report import class_intervals, failure, frontier
from m3_agent import conservative
from study_report import at_deadline
from delivery import bounded_evidence


class SealedStudy(TestCase):
    def test_merged_evidence_preserves_every_candidate_and_the_raw_observation(self):
        extra = [f"issue#{i}" for i in range(1, 17)]
        answer = {
            **conservative(),
            "duplicates": [{"issue": 99, "evidence": "issue#99"}],
            "files": [{"path": "src/a.py", "evidence": "src/a.py:1-2"}],
            "evidence_refs": [*extra, "issue#99", "src/a.py:1-2"],
        }
        delivered, removed = bounded_evidence(answer)
        self.assertEqual(removed, 2)
        self.assertEqual(delivered["evidence_refs"], ["issue#99", "src/a.py:1-2", *extra[:14]])
        self.assertEqual(len(answer["evidence_refs"]), 18)
        self.assertEqual(delivered["duplicates"], answer["duplicates"])

    def test_changing_output_directory_cannot_open_the_same_dataset_again(self):
        with TemporaryDirectory() as tmp:
            m1 = Path(tmp)
            manifests = {"heldout_time": "one", "heldout_repo": "two"}
            heldout_protocol.bind_dataset(m1, m1 / "a", manifests, "frozen")
            heldout_protocol.bind_dataset(m1, m1 / "a", manifests, "frozen")
            with self.assertRaises(ValueError):
                heldout_protocol.bind_dataset(m1, m1 / "b", manifests, "frozen")
            with self.assertRaises(ValueError):
                heldout_protocol.bind_dataset(m1, m1 / "a", manifests, "new-reg")

    def test_committed_protocol_and_unopened_input_hashes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            data = Path(temp) / "private"
            config = {
                "model": {"api_model": "local"},
                "runner": {"wall_seconds": 120},
                "budget": {"IA_BUDGET_CNY": 20},
            }
            write_json(root / "configs/experiment.json", config)
            for name in (
                "configs/label_map/selected.json",
                "docs/m5-dev-results.json",
                "docs/m5-verification.json",
            ):
                write_json(root / name, {})
            code = root / "scripts/test_core.py"
            code.parent.mkdir()
            code.write_bytes(b"def measure(): return 1\n")
            code_hash = {"test_core.py": checksum(code)}

            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL)

            git("init", "-q")
            git("config", "core.autocrlf", "false")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("add", ".")
            git("commit", "-qm", "Synthetic source")
            manifests = {}
            for name in ("heldout_repo", "heldout_time", "time_probe", "dev"):
                file = data / "manifests" / (name + ".json")
                write_json(file, [])
                manifests[name] = checksum(file)
            reg = {
                "source_commit": git("rev-parse", "HEAD").decode().strip(),
                "model": config["model"],
                "runner": config["runner"],
                "budget_cny": 20,
                "runner_and_retrieval_hashes": code_hash,
                "eval_code_sha256": code_hash,
                "label_map_sha256": checksum(root / "configs/label_map/selected.json"),
                "dev_result_sha256": checksum(root / "docs/m5-dev-results.json"),
                "dev_verification_sha256": checksum(root / "docs/m5-verification.json"),
                "scoring_record_sha256": {},
                "manifests": manifests,
            }
            file = root / "docs/preregistration.json"
            write_json(file, reg)
            git("add", "docs/preregistration.json")
            git("commit", "-qm", "Register")
            with (
                patch.object(heldout_protocol, "ROOT", root),
                patch.object(heldout_protocol, "source_hashes", return_value=code_hash),
            ):
                self.assertEqual(heldout_protocol.validate_prereg(data), (reg, checksum(file)))
                write_json(data / "manifests/heldout_repo.json", ["unexpected"])
                with self.assertRaisesRegex(ValueError, "checksum"):
                    heldout_protocol.validate_prereg(data)
                write_json(file, {})
                with self.assertRaisesRegex(ValueError, "committed unchanged"):
                    heldout_protocol.validate_prereg(data)

    def test_late_credit_is_removed_without_rewriting_the_metered_run(self):
        raw = {"answer": {**conservative(), "label": "bug"}, "elapsed_seconds": 120.01, "cny_ceiling": 0.001}
        self.assertEqual(at_deadline(raw, 120)["case_status"], "wall_abstention")
        self.assertEqual(at_deadline(raw, 120)["answer"], conservative())
        self.assertEqual(at_deadline(raw, 120)["cny_ceiling"], 0.001)
        self.assertEqual(raw["answer"]["label"], "bug")
        self.assertEqual(at_deadline(dict(raw, elapsed_seconds=120), 120)["answer"]["label"], "bug")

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
