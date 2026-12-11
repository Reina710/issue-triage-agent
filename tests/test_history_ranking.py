"""Check the replay features that depend on text versions, cross-repository links and Git ancestry."""

import json
import sys
from pathlib import Path
from subprocess import run
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from history_routes import EarlierLinks, extract, mentioned
from m2_snapshot import Snapshots
from repair_backfill import fill_slots
from repair_history import RepairIndex

OLD = "2024-01-01T00:00:00Z"
WHEN = "2025-01-01T00:00:00Z"
NEW = "2025-02-01T00:00:00Z"


def test_old_reference_requires_earlier_creation_and_visible_comment_edit():
    rows = {
        1: {"created": OLD, "comments": []},
        2: {
            "created": "2024-03-03T00:00:00Z",
            "comments": [(OLD, NEW, "Duplicate of #1")],
        },
        3: {
            "created": "2024-04-01T00:00:00Z",
            "comments": [
                (OLD, OLD, "Duplicate of other/repo#1"),
                (OLD, OLD, "Duplicate of #5"),
            ],
        },
        4: {
            "created": "2024-06-01T00:00:00Z",
            "comments": [(OLD, OLD, "Duplicate of #1")],
        },
        5: {"created": NEW, "comments": []},
    }
    graph = EarlierLinks(rows, "own/repo")
    assert graph.prior_targets(2, WHEN) == set()
    assert graph.prior_targets(3, WHEN) == set()
    assert graph.prior_targets(4, WHEN) == {1}
    assert graph.prior_targets(4, rows[4]["created"]) == set()
    assert mentioned(
        "other/repo#9 https://github.com/else/repo/issues/77 #2 own/repo#1 #2",
        "own/repo",
    ) == [2, 1]


def test_semantic_model_sees_only_visible_title_and_body(monkeypatch):
    rows = {
        n: {
            "created": OLD,
            "body": "unavailable text" if n == 1 else "old text",
            "body_since": NEW if n == 1 else OLD,
            "comments": [],
        }
        for n in (1, 2)
    }
    graph = EarlierLinks(rows, "own/repo")
    monkeypatch.setattr(graph, "recent", lambda *args: {})

    class Index:
        def view(self, n, when):
            if n not in rows:
                return None
            return {
                "title": "earlier heading",
                "issue": n,
                "ref": f"issue#{n}",
                "created_at": OLD,
                "state": "open",
            }

    class Model:
        def scores(self, q, docs, deadline):
            assert (
                len(docs) == 2
                and "unavailable text" not in str(docs)
                and "old text" in str(docs)
            )
            return [1.5] * len(docs)

    results = extract(
        Index(),
        graph,
        Model(),
        3,
        WHEN,
        {"title": "compare", "body": "#1 #2 #3 #800"},
        [],
        [0] * 10,
        monotonic() + 5,
    )
    assert {r["issue"] for r in results} == {1, 2}
    assert all(r["mentioned"] for r in results)


def test_repair_history_starts_at_observed_commit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                *args,
            ],
            cwd=repo,
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    (repo / "serialization.py").write_text(
        "def serialize_dict(value):\n    return dict(value)\n", encoding="utf-8"
    )
    git("add", ".")
    git("commit", "-qm", "fix serialization of dict values")
    old = git("rev-parse", "HEAD")
    (repo / "future_codec.py").write_text(
        "def future_codec(value):\n    return value\n", encoding="utf-8"
    )
    git("add", ".")
    git("commit", "-qm", "fix future_codec serialization")
    new = git("rev-parse", "HEAD")
    events = [
        {
            "id": 1,
            "timestamp": OLD,
            "before": "0" * 40,
            "after": old,
            "activity_type": "push",
        },
        {
            "id": 2,
            "timestamp": NEW,
            "before": old,
            "after": new,
            "activity_type": "push",
        },
    ]
    service = RepairIndex(Snapshots(repo / ".git", events, tmp_path / "trees", None))
    when = {
        "title": "serialize_dict serialization.py fails",
        "body": "Values in serialize_dict are lost.",
    }
    end = monotonic() + 15
    revision, rows = service.retrieve(WHEN, when, [], end)
    assert revision["commit"] == old and [v[0] for v in rows] == ["serialization.py"]
    assert service.anchor(revision, "serialization.py", when, end) == 1
    docs, changes = service.snapshot(old, end)
    assert "future_codec.py" not in docs
    assert all("future_codec.py" not in paths for _, paths in changes)


def test_backfill_preserves_every_original_evidence_reference_and_cap():
    original = [{"path": "a.py", "evidence": "a.py:5-7"}]
    proposed = [
        {"path": "a.py", "evidence": "a.py:7-9"},
        {"path": "b.py"},
        {"path": "c.py"},
    ]
    assert fill_slots(original, proposed) == [original[0], proposed[1]]
    already_full = proposed + [{"path": "d.py"}]
    assert fill_slots(already_full, [{"path": "e.py"}]) == already_full


def test_current_app_decisions_match_public_paired_cases():
    root = Path(__file__).resolve().parents[1]

    def load_file(name):
        return json.loads((root / name).read_bytes())

    model = load_file("configs/history-ranking.json")
    duplicates = load_file("docs/history-duplicate-results.json")
    files = load_file("docs/history-file-backfill.json")
    assert model["manual"] == duplicates["adopt_manual"] is True
    assert model["automatic"] == duplicates["automatic_quality_pass"] is False
    assert (
        model["study_contract"] == duplicates["contract"]
        and model["weights"] == duplicates["weights"]
    )
    assert files["adopt"]
    for name, s in duplicates["groups"].items():
        if name == "train":
            continue
        cases = [r for r in duplicates["paired_changes"] if r["phase"] == name]
        assert s["new_visible"] - s["old_visible"] == s["gained"] - s["lost"]
        assert len({r["id"] for r in cases}) == s["gained"] + s["lost"]
        assert s["new_links"] == s["old_links"]
    for name, s in files["groups"].items():
        gains = [r for r in files["gains"] if r["group"] == name]
        assert len({r["id"] for r in gains}) == s["new_hits"] - s["old_hits"]
        assert s["old_hits"] == s["same_count_hits"] and s["lost"] == 0
