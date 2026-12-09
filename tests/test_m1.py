import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from m1_audit_score import agreement
from m1_dataset import task_split, time_probe
from m1_gold import derive
from m1_probe import score
from model_identity import ModelChanged, verify_catalog, verify_response


CONFIG = json.loads((ROOT / "configs/experiment.json").read_text(encoding="utf-8"))
MAPS = json.loads((ROOT / "configs/label_map/selected.json").read_text(encoding="utf-8"))
REPO = "vitejs/vite"
FREEZE = "2026-12-09T02:00:00Z"
SETTINGS = {**CONFIG["data"], "labels": MAPS["labels"]}


class GitHubFixture:
    def pr_files(self, repo, number):
        return [{"filename": name} for name in ("src/example.ts", "src/example.spec.ts")]


def event(kind, timestamp, **fields):
    return {"__typename": kind, "createdAt": timestamp, "id": f"{kind}/{timestamp}", **fields}


class GoldTests(unittest.TestCase):
    def test_timeline_close_skew_after_close_labels_and_merged_source_files(self):
        issue = {
            "id": "issue", "number": 4, "createdAt": "2026-11-05T00:00:00Z",
            "closedAt": "2026-11-06T00:00:00Z", "lastEditedAt": None,
        }
        events = [
            event("LabeledEvent", "2026-11-05T00:01:00Z", label={"name": "p5-urgent"}),
            event("ClosedEvent", "2026-11-06T00:00:01Z", duplicateOf=None, stateReason="COMPLETED",
                  closer={"number": 10, "mergedAt": "2026-11-06T00:00:00Z",
                          "repository": {"nameWithOwner": REPO}}),
            event("LabeledEvent", "2026-11-06T00:04:00Z", label={"name": "invalid"}),
            event("RenamedTitleEvent", "2026-12-10T00:00:00Z", previousTitle="Original"),
        ]
        result = derive(issue, REPO, events, [], MAPS["repositories"][REPO], FREEZE, GitHubFixture())
        self.assertEqual("bug", result["label_gold"])
        self.assertEqual("Original", result["initial_title"])
        self.assertEqual(["src/example.ts"], result["files_gold"])
        self.assertEqual(10, result["file_evidence"]["src/example.ts"][0]["pr"])

    def test_duplicate_unmark_replays_without_matching_outgoing_duplicate(self):
        issue = {
            "id": "issue", "number": 4, "createdAt": "2026-11-05T00:00:00Z",
            "closedAt": "2026-11-06T00:00:00Z", "lastEditedAt": None,
        }
        target = {"number": 1, "createdAt": "2026-11-03T00:00:00Z", "repository": {"nameWithOwner": REPO}}
        source = {**target, "number": 4, "createdAt": issue["createdAt"]}
        events = [
            event("MarkedAsDuplicateEvent", "2026-11-05T00:04:00Z", duplicate=source, canonical=target),
            event("UnmarkedAsDuplicateEvent", "2026-11-05T00:05:00Z", duplicate=source),
            event("ClosedEvent", issue["closedAt"], duplicateOf=None, stateReason="COMPLETED", closer=None),
            event("MarkedAsDuplicateEvent", "2026-11-07T00:04:00Z", duplicate=target, canonical=source),
        ]
        result = derive(issue, REPO, events, [], MAPS["repositories"][REPO], FREEZE, GitHubFixture())
        self.assertIsNone(result["duplicate_gold"])
        self.assertIsNone(result["label_gold"])


class SplitsTests(unittest.TestCase):
    def test_retains_unmatched_positive_and_excludes_rare_labels(self):
        rows = []
        for number, topic, duplicate in ((1, "bug", 10), (2, None, 11), (3, "bug", None)):
            rows.append({
                "repo": REPO, "number": number, "topic_at_close": topic,
                "duplicate_gold": duplicate, "duplicate_ambiguous": False, "unchanged_body": True,
                "label_gold": "duplicate" if duplicate else "bug", "files_gold": [], "repair_prs": [],
                "created_at": f"2026-11-0{number}T00:00:00Z",
            })
        manifest, counts = task_split(rows, SETTINGS, "seed", False)
        self.assertEqual(2, counts["duplicate_positive"])
        self.assertEqual(1, counts["duplicate_matched_negative"])
        self.assertIsNone(manifest["duplicate"][-1]["negative"])
        self.assertEqual(set(SETTINGS["labels"]), set(counts["macro_f1_excluded"]))
        self.assertEqual({"label", "duplicate", "files"}, set(counts["descriptive_only"]))

    def test_time_probe_is_deterministic_and_balanced(self):
        main = CONFIG["repositories"]["main"]
        rows = {repo: [{"repo": repo, "number": n} for n in range(1, 61)] for repo in main}
        sample = time_probe(rows, main, SETTINGS)
        self.assertEqual(sample, time_probe(rows, main, SETTINGS))
        for repo in main:
            self.assertEqual(25, sum(row["repo"] == repo for row in sample))


class IdentityAndScoreTests(unittest.TestCase):
    def test_backend_fingerprint_changes_stop_the_next_result(self):
        model = CONFIG["model"]
        alias = model["api_model"]
        with TemporaryDirectory() as directory:
            lock = Path(directory) / "identity.json"
            response = {"model": alias, "system_fingerprint": "a"}
            verify_response(model, response, lock)
            verify_response(model, response, lock)
            with self.assertRaises(ModelChanged):
                verify_response(model, {**response, "system_fingerprint": "b"}, lock)
            with self.assertRaises(ModelChanged):
                verify_catalog(model, {"data": [{"id": alias, "name": "new version"}]})

    def test_incomplete_human_label_pairs_and_probe_title_echo(self):
        self.assertEqual(0.5, agreement([("a", "a"), ("a", "b")])["agreement"])
        self.assertEqual(0.0, agreement([("a", "a"), ("a", "b")])["kappa"])
        title = "this is a sufficiently long title that should never be counted as a memorized excerpt"
        payload = {"body_excerpt": title, "issue_number": None, "fix_paths": []}
        response = {"choices": [{"message": {"content": json.dumps(payload)}}]}
        source = {"title": title, "body": title, "lastEditedAt": None}
        self.assertFalse(score(response, {"number": 1, "files_gold": [], "unchanged_body": True}, source)["any"])


if __name__ == "__main__":
    unittest.main()
