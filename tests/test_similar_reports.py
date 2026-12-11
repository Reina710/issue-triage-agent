import copy
import json
import sys
from hashlib import sha256
from pathlib import Path
from time import monotonic

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from m2_search import IssueIndex
from m2_tools import canonical
from m9_similar import history_actions, public_rows
from similar_rank import fit, order, visible_candidates
from similar_reports import ReportIndex, rank_reports, reproduction_keys, useful_body

WHEN = "2025-03-01T00:00:00Z"
OLD = "2024-01-01T00:00:00Z"
LATER = "2025-05-01T00:00:00Z"
JOB = {"repo": "example/project", "issue": 8, "created": WHEN}


def row(n, title, body, created=OLD):
    return {
        "number": n,
        "created": created,
        "titles": [[created, title]],
        "body": body,
        "body_since": created,
        "changes": [],
        "comments": [],
    }


class LocalTitles(IssueIndex):
    def __init__(self, rows):
        self.rows = rows

    def search(self, query, when, limit, label, deadline):
        ns = [n for n in sorted(self.rows) if self.view(n, when)]
        return [{**self.view(n, when), "ranks": {"cosine": 0.6}} for n in ns[:limit]]


def test_future_text_cannot_change_rank_or_document_frequency():
    initial = {"title": "Array merge", "body": "DeepMerge drops the terminal array item."}
    old = {
        1: row(1, "Array merge", "DeepMerge drops the terminal array item."),
        2: row(2, "Two arrays", "Concatenate"),
    }
    base = rank_reports(
        ReportIndex(old), LocalTitles(old), "example/project", 8, WHEN, initial, [], monotonic() + 5
    )
    future = copy.deepcopy(old)
    future[1]["titles"].append([WHEN, "A heading first seen at issue creation"])
    future[3] = row(3, initial["title"], initial["body"], WHEN)
    future[4] = row(4, initial["title"], initial["body"], LATER)
    actual = rank_reports(
        ReportIndex(future), LocalTitles(future), "example/project", 8, WHEN, initial, [], monotonic() + 5
    )
    assert base == actual
    future[2].update(body_since=WHEN, body="One private clue UniqueNeedleTerm")
    hidden, _ = ReportIndex(future).body_search(
        {"title": "UniqueNeedleTerm", "body": ""}, 8, WHEN, monotonic() + 5
    )
    assert 2 not in hidden


def test_manual_cap_preserves_visible_slots_and_owner():
    r = {
        "issue": 3,
        "ref": "issue#3",
        "created_at": OLD,
        "title": "One report",
        "body_rank": 1,
        "title_rank": 2,
    }
    ranked = [{**r, "issue": i, "ref": f"issue#{i}"} for i in range(1, 8)]
    pinned = {"answer": {"duplicates": [{"issue": 1}, {"issue": 2}, {"issue": 3}, {"issue": 4}]}}
    assert [x["issue"] for x in public_rows(JOB, pinned, ranked)] == [5]
    assert [x["issue"] for x in visible_candidates([], ranked)] == [1, 2, 3]
    for invalid in (
        {**r, "created_at": WHEN},
        {**r, "ref": "issue#7"},
        {**r, "issue": 8, "ref": "issue#8"},
    ):
        with pytest.raises(ValueError):
            public_rows(JOB, {"answer": {"duplicates": []}}, [invalid])


def test_legacy_and_current_traces_recover_only_verified_issue_receipts(tmp_path):
    item = {"issue": 3, "ref": "issue#3", "title": "Historic", "created_at": OLD}
    obj = {"ok": True, "repo": JOB["repo"], "as_of": WHEN, "data": {"hits": [item]}}
    raw = canonical(obj)
    digest = sha256(raw).hexdigest()
    (tmp_path / "objects").mkdir()
    (tmp_path / "objects" / digest).write_bytes(raw)
    run = "old"
    ptr = tmp_path / "calls" / sha256(run.encode()).hexdigest()
    ptr.mkdir(parents=True)
    (ptr / ("a" * 64)).write_text(digest, encoding="ascii")
    action = {"name": "search_issues", "refs": ["issue#3"]}
    old = {"steps": [{"tools": [action]}]}
    assert history_actions(old, tmp_path, JOB, [run]) == [("search_issues", obj["data"])]
    new = {"steps": [{"tools": [{**action, "result_sha256": digest}]}]}
    assert history_actions(new, tmp_path, JOB, []) == history_actions(old, tmp_path, JOB, [run])
    (tmp_path / "objects" / digest).write_bytes(b"{}")
    with pytest.raises(ValueError):
        history_actions(new, tmp_path, JOB, [])


def test_text_and_links_are_only_search_features():
    assert (
        useful_body("### Describe the bug\nArray merges fail\n### System Info\nversion dump")
        == "Array merges fail"
    )
    assert reproduction_keys("https://stackblitz.com/edit/demo-code?file=x") == {
        "repro/stackblitz.com/demo-code"
    }
    assert not reproduction_keys("https://stackblitz.com.attacker.invalid/edit/demo-code")


def test_learning_is_deterministic_and_uses_captured_positives():
    a = {"issue": 2, "features": [1, 0.9, 0.9, 1, 1, 0, 1], "fusion": 0.5, "title_rank": 1}
    b = {"issue": 4, "features": [0.1, 0.1, 0.3, 0, 0.2, 0, 0], "fusion": 0.4, "title_rank": None}
    weights = fit([([a, b], 2), ([b], None)])
    assert fit([([a, b], 2)]) == weights
    assert order([b, a], "pairwise", weights)[0] == a


def test_public_historical_pairs_reproduce_equal_size_comparison_and_app_choice():
    root = Path(__file__).resolve().parents[1]
    results = json.loads((root / "docs/similar-reports-results.json").read_bytes())
    policy = json.loads((root / "configs/similar-reports.json").read_bytes())
    rows = results["historical_positive_audit"]
    test = results["groups"]["earlier_test"]
    assert len({r["issue"] for r in rows}) == len(rows) == test["positive"]
    assert all(r["github_evidence_id"] and r["target"] > 0 for r in rows)
    for key, method in (("title_rank", "title"), ("selected_rank", results["model"]["method"])):
        assert sum(r[key] is not None and r[key] <= 3 for r in rows) == test[method]["top3"]
    assert policy["on_demand"] == results["on_demand"] == results["model"]["method"]
    assert policy["automatic"] == results["automatic"] and policy["weights"] == results["model"]["weights"]
