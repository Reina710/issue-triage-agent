import json
import sys
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from m3_agent import Replay, conservative
from m9_agent import delivery
from named_file import append_named
from reported_source import source_link

WHEN = "2026-06-02T00:00:00Z"
SHA = "a" * 40
FILE = "package/engine/lexer.py"
REPO = "example/project"


def original():
    return {
        "answer": {
            **conservative(),
            "label": "bug",
            "reply_draft": "Please review the report.",
        },
        "trace": [
            {
                "decision": "finalized",
                "step": 1,
                "tools": [{"name": "finish", "issues": []}],
                "prompt_tokens": 1,
                "completion_tokens": 1,
            }
        ],
        "elapsed_seconds": 3,
        "tokens": 2,
        "budget_exhausted": False,
        "ungrounded": 0,
    }


class Box:
    as_of = WHEN

    def __init__(self, different_commit=False):
        self.calls = []
        self.different_commit = different_commit
        snapshot = SimpleNamespace(
            revision=lambda _: {"commit": SHA},
            entries=lambda *_: [
                (FILE, b"oid", 100),
                ("test/test_app.py", b"oid2", 100),
            ],
        )
        self.repository = SimpleNamespace(repo=REPO, snapshots=snapshot)

    def call(self, name, args, deadline):
        self.calls.append((name, args))
        assert name == "read_file" and args == {
            "as_of": WHEN,
            "path": FILE,
            "start": 1,
            "end": 3,
        }
        return {
            "ok": True,
            "repo": REPO,
            "as_of": WHEN,
            "data": {
                "commit": "b" * 40 if self.different_commit else SHA,
                "path": FILE,
                "ref": FILE + ":1-3",
                "lines": ["from package import lexer"],
            },
        }


def test_worker_produces_a_verified_named_file_link(tmp_path):
    raw = original()
    box = Box()
    result = append_named(
        raw,
        raw,
        box,
        {"title": "Failure", "body": FILE},
        Replay(tmp_path, "case"),
        tmp_path,
        tmp_path,
        monotonic() + 20,
    )
    assert raw["answer"]["files"] == [] and result["named_source_path"] == FILE
    delivered = delivery(result, tmp_path, {"repo": REPO, "issue": 10, "created": WHEN})
    assert delivered["answer"]["files"] == [{"path": FILE, "evidence": FILE + ":1-3"}]
    assert delivered["links"] == [f"https://github.com/{REPO}/blob/{SHA}/{FILE}#L1-L3"]
    assert len(box.calls) == 1


def test_preserves_abstention_deadline_and_duplicate_path(tmp_path):
    box = Box()
    files = [{"path": FILE, "evidence": FILE + ":1-3"}]
    for changes, existing, remaining in [
        ({"case_status": "transport_abstention"}, [], 30),
        ({}, [], 0),
        ({}, files, 30),
    ]:
        raw = {**original(), **changes}
        deployed = {**raw, "answer": {**raw["answer"], "files": existing}}
        out = append_named(
            raw,
            deployed,
            box,
            {"title": FILE, "body": ""},
            Replay(tmp_path, "case"),
            tmp_path,
            tmp_path,
            monotonic() + remaining,
        )
        assert out is deployed
    assert box.calls == []


def test_named_file_refuses_a_receipt_from_another_commit(tmp_path):
    raw = original()
    with pytest.raises(ValueError, match="snapshot"):
        append_named(
            raw,
            raw,
            Box(True),
            {"title": FILE, "body": ""},
            Replay(tmp_path, "wrong"),
            tmp_path,
            tmp_path,
            monotonic() + 20,
        )


def test_detail_link_requires_an_earlier_revision_and_an_actual_read():
    revision = {"observed_at": "2026-06-01T00:00:00Z", "commit": SHA}
    snapshot = SimpleNamespace(
        revision=lambda _: revision,
        entries=lambda *_: [(FILE, b"oid", 10)],
        read_file=lambda *_: {
            **revision,
            "path": FILE,
            "ref": FILE + ":1-2",
            "start": 1,
            "end": 2,
            "lines": ["# lexer", "class Lexer:"],
        },
    )
    names = [tuple(FILE.split("/"))]
    link = source_link(snapshot, REPO, WHEN, names, [], monotonic() + 10)
    assert link["url"] == f"https://github.com/{REPO}/blob/{SHA}/{FILE}#L1-L2"
    assert source_link(snapshot, REPO, WHEN, names, [FILE], monotonic() + 10) is None
    assert (
        source_link(
            snapshot, REPO, WHEN, names, ["a", "b", "c", "d", "e"], monotonic() + 10
        )
        is None
    )
    revision["observed_at"] = WHEN
    with pytest.raises(ValueError, match="earlier"):
        source_link(snapshot, REPO, WHEN, names, [], monotonic() + 10)


def test_public_development_and_independent_measures_reconcile():
    root = Path(__file__).resolve().parents[1] / "docs"
    study = json.loads((root / "reported-source-results.json").read_bytes())
    independent = json.loads((root / "named-file-independent.json").read_bytes())
    parts = study["groups"].values()
    assert sum(p["visible_hits"] - p["automatic_hits"] for p in parts) == len(
        study["gains"]
    )
    assert (
        sum(p["issues"] for p in parts) == 472
        and sum(p["scored"] for p in parts) == 138
    )
    assert all(g["repair_prs"] and g["source"] for g in study["gains"])
    fresh = independent["cases"]
    assert independent["scored"] == len({r["id"] for r in fresh}) == len(fresh)
    assert independent["hits"] == sum(
        any(r["path"] in pr["source_paths"] for pr in r["pulls"]) for r in fresh
    )
    assert independent["passed"] == (
        len(fresh) >= 10 and independent["hits"] >= 0.6 * len(fresh)
    )
    assert independent["predictions_sha256"] in (
        root / "reported-source-method.md"
    ).read_text(encoding="utf8")
