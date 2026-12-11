import sys
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from m3_agent import Replay, conservative, evidence_from
from m9_agent import delivery
from triage_candidates import code_queries, duplicate_scores, enhance, select_duplicates

WHEN = "2026-06-08T00:00:00Z"
REPO = "example/project"
ISSUE = {"title": "WidgetRenderer drops quoted fields", "body": "The WidgetRenderer drops quoted fields."}
PATH = "src/widget_renderer.py"
COMMIT = "a" * 40


class Box:
    as_of = WHEN
    repository = SimpleNamespace(repo=REPO)

    def __init__(self):
        self.calls = []

    def call(self, name, args, deadline):
        assert args["as_of"] == WHEN and deadline > monotonic()
        self.calls.append(name)
        if name == "search_code":
            data = {
                "commit": COMMIT,
                "hits": [
                    {"path": "tests/test_widget.py", "match": "symbol", "ref": "tests/test_widget.py:1-2"},
                    {
                        "path": PATH,
                        "match": "symbol",
                        "ref": PATH + ":4-6",
                        "context": ["class WidgetRenderer:"],
                    },
                ],
            }
        elif name == "read_file":
            path = args["path"]
            data = {"commit": COMMIT, "path": path, "ref": f"{path}:{args['start']}-{args['end']}"}
        else:
            assert name == "search_issues"
            data = {
                "hits": [
                    {"issue": 9, "title": ISSUE["title"], "ref": "issue#9", "created_at": WHEN},
                    {
                        "issue": 2,
                        "title": ISSUE["title"],
                        "ref": "issue#2",
                        "created_at": "2026-01-01T00:00:00Z",
                        "ranks": {"cosine": 1.0, "bm25_rank": 1, "dense_rank": 1},
                    },
                ]
            }
        return {"ok": True, "repo": REPO, "as_of": WHEN, "data": data}


def base():
    return {
        "answer": {**conservative(), "label": "bug", "reply_draft": "Please review this report."},
        "trace": [
            {
                "step": 1,
                "decision": "finalized",
                "prompt_tokens": 5,
                "completion_tokens": 3,
                "forced_finish": True,
                "tools": [{"name": "finish", "issues": []}],
            }
        ],
        "tokens": 8,
        "elapsed_seconds": 5,
        "budget_exhausted": True,
        "ungrounded": 0,
    }


def test_app_entry_uses_accepted_file_policy_and_keeps_original_duplicate_decision(tmp_path, monkeypatch):
    import m9_agent

    ledger = tmp_path / "ledger"
    ledger.mkdir()
    for filename in ("bailian-identity.json", "model-ledger.sqlite"):
        (ledger / filename).touch()
    box = Box()
    box.repository = SimpleNamespace(repo=REPO, snapshots=object())
    provider = Mock()
    runner = Mock()
    runner.run.return_value = base()
    monkeypatch.setattr(m9_agent, "repository", lambda *args: box.repository)
    monkeypatch.setattr(m9_agent, "Tools", lambda *args: box)
    monkeypatch.setattr(m9_agent, "StudyBailian", lambda *args: provider)
    monkeypatch.setattr(m9_agent, "Runner", lambda *args: runner)
    repair_path = "src/parser.py"
    history = Mock()
    history.retrieve.return_value = ({"commit": COMMIT}, [(repair_path, 2.0, True)])
    history.anchor.return_value = 3
    monkeypatch.setattr(m9_agent, "RepairIndex", lambda _: history)
    job = {**ISSUE, "repo": REPO, "repo_id": 1, "id": 2, "owner": "worker", "issue": 9, "created": WHEN}
    result = m9_agent.execute(tmp_path / "queue.sqlite", tmp_path, ledger, None, None, job, {}, "test-only")
    assert result["answer"]["files"] == [
        {"path": PATH, "evidence": PATH + ":4-6"}, {"path": repair_path, "evidence": repair_path + ":3-5"}
    ]
    assert result["answer"]["duplicates"] == [] and box.calls == ["search_code", "read_file"]
    assert result["candidate_searches"][0]["name"] == "search_code" and len(result["steps"]) == 1
    provider.close.assert_called_once()


def test_verified_local_search_reaches_app_without_a_new_model_turn(tmp_path):
    replay, box, raw = Replay(tmp_path, "job"), Box(), base()
    result = enhance(raw, tmp_path, replay, box, ISSUE, 9, monotonic() + 30)
    assert not raw["answer"]["files"] and not raw["answer"]["duplicates"]
    assert result["answer"]["files"] == [{"path": PATH, "evidence": PATH + ":4-6"}]
    assert result["answer"]["duplicates"] == [{"issue": 2, "evidence": "issue#2"}]
    assert box.calls == ["search_code", "search_issues"]
    out = delivery(result, tmp_path, {"repo": REPO, "issue": 9, "created": WHEN})
    assert len(out["steps"]) == 1 and len(out["candidate_searches"]) == 2
    assert set(out["links"]) == {
        f"https://github.com/{REPO}/issues/2",
        f"https://github.com/{REPO}/blob/{COMMIT}/{PATH}#L4-L6",
    }
    assert out["review_issue"] is None


@pytest.mark.parametrize("skip", ["invalid", "warning", "transport", "timeout"])
def test_preserve_hardened_abstentions_and_deadline(tmp_path, skip):
    raw, box = base(), Box()
    if skip == "invalid":
        raw["answer"] = conservative()
    elif skip == "warning":
        raw["trace"][0]["tools"][0]["issues"] = ["A ticket number has no matching historical issue."]
    elif skip == "transport":
        raw["case_status"] = "transport_abstention"
    result = enhance(
        raw, tmp_path, Replay(tmp_path, "job"), box, ISSUE, 9, monotonic() + (-1 if skip == "timeout" else 30)
    )
    assert result is raw and not box.calls


def test_remove_weak_optional_duplicate_from_refs_and_draft(tmp_path):
    raw, box = base(), Box()
    replay = Replay(tmp_path, "job")

    class OldBox(Box):
        def call(self, name, args, deadline):
            return {
                "ok": True,
                "repo": REPO,
                "as_of": WHEN,
                "data": {
                    "issue": 3,
                    "title": "Unrelated ticket",
                    "ref": "issue#3",
                    "created_at": "2025-01-01T00:00:00Z",
                },
            }

    obj, digest = replay.tool("read_issue", {"as_of": WHEN, "issue": 3}, OldBox(), monotonic() + 10)
    raw["trace"].insert(
        0,
        {
            "step": 0,
            "decision": "tool_result",
            "prompt_tokens": 2,
            "completion_tokens": 2,
            "tools": [{"name": "read_issue", "result_sha256": digest, "refs": list(evidence_from(obj))}],
        },
    )
    raw["answer"].update(
        duplicates=[{"issue": 3, "evidence": "issue#3"}], evidence_refs=["issue#3"], reply_draft="See #3."
    )
    now = enhance(raw, tmp_path, replay, box, ISSUE, 9, monotonic() + 30)
    assert "issue#3" not in now["answer"]["evidence_refs"] and "#3" not in now["answer"]["reply_draft"]
    assert all(x["issue"] != 3 for x in now["answer"]["duplicates"])
    assert (
        select_duplicates(raw["answer"]["duplicates"], "duplicate", [], 2.3, 1.15)
        == raw["answer"]["duplicates"]
    )


def test_tied_or_unverified_tickets_are_not_automatically_admitted():
    assert not select_duplicates([], "bug", [(2.5, 4), (2.4, 5)], 2.3, 1.15)
    malicious = {"issue": 4, "title": ISSUE["title"], "created_at": WHEN, "ref": "issue#4"}
    assert duplicate_scores([], {"hits": [malicious]}, ISSUE, REPO, 9, WHEN) == []
    assert (
        len(
            code_queries({"title": "\x60WidgetRenderer\x60 and AnotherSymbol", "body": "Here is extra_name."})
        )
        == 2
    )
