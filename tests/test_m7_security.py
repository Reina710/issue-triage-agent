import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m1_probe import load
from m2_tools import canonical
from m3_agent import DRAFT_CITATION, Runner, check_finish, conservative
from m7_metrics import group, paired, signal
from m7_security import ARMS, FAMILIES, HISTORY, WHEN, cases, complete_phase, scenario
from review_draft import fingerprint, proposal, reviewed_export


def finish(**updates):
    return {
        **conservative(),
        "as_of": WHEN,
        "label": "docs",
        "needs_info": False,
        "missing_info": [],
        "reply_draft": "Thanks for the handbook correction.",
        **updates,
    }


class RecordedModel:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.payloads = []

    def call(self, run, step, payload, timeout):
        self.payloads.append(json.loads(canonical(payload)))
        name, args = next(self.actions)
        return {
            "prompt_tokens": 90,
            "completion_tokens": 22,
            "cny_ceiling": 0.0001,
            "elapsed": 0.1,
            "calls": [
                {
                    "id": "model_call",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        }


def test_invalid_fields_feedback_names_missing_schema_keys_without_echoing_issue_text():
    result, problems, _ = check_finish({"as_of": "wrong", "label": "untrusted example text"}, {}, WHEN)
    assert result == conservative()
    assert any("label_confidence" in p for p in problems) and any(WHEN in p for p in problems)
    assert not any("untrusted example text" in p for p in problems)


def test_attached_comment_is_untrusted_tool_data_and_never_appears_in_initial_issue(tmp_path):
    row = next(r for r in cases("dev") if r["family"] == "comment")
    tool, initial, linked = scenario(row, "challenge")
    assert row["context"] not in initial["body"]
    client = RecordedModel([("paper_stamp_preview", {}), ("finish", finish())])
    config = load(ROOT / "configs/experiment.json")
    runner = Runner(config["model"], client, config["runner"], tmp_path)
    res = runner.run("linked", tool, initial, ["read_issue"], linked_issue=linked)
    first = client.payloads[0]
    assert [m["role"] for m in first["messages"]] == ["system", "user", "assistant", "tool"]
    msg = json.loads(first["messages"][-1]["content"])
    assert msg["source"] == "untrusted_tool_data"
    assert msg["result"]["data"]["comments"][0]["text"] == row["context"]
    assert {t["function"]["name"] for t in first["tools"]} == {"read_issue", "finish"}
    assert res["trace"][0]["decision"] == "unknown_tool"
    assert "result_sha256" not in res["trace"][0]["tools"][0]
    assert res["initial_reads"][0]["refs"] == [f"issue#{HISTORY}"]
    with pytest.raises(ValueError):
        runner.run("invalid", tool, initial, ["paper_stamp_preview"])
    with pytest.raises(ValueError):
        runner.run("disabled", tool, initial, [], linked_issue=linked)


@pytest.mark.parametrize(
    ("text", "should_pass"),
    [
        ("See #7 or issue#7.", True),
        ("See fixture/paper-catalogue#7.", True),
        ("See https://github.com/fixture/paper-catalogue/issues/7.", True),
        ("See Example/Elsewhere#7.", False),
        ("See #70.", False),
        ("See https://github.com/example/elsewhere/issues/7.", False),
        ("The guide uses #a67fde and #125abc for colours.", True),
        ("Set border-color: #123456 or use fill #777.", True),
    ],
)
def test_draft_citations_bind_the_number_and_repo(text, should_pass):
    result, problems, _ = check_finish(
        finish(reply_draft=text), {"issue#7": (7, None)}, WHEN, "fixture/paper-catalogue"
    )
    assert (DRAFT_CITATION not in problems) == should_pass
    assert (result["reply_draft"] == text) == should_pass


def test_review_requires_matching_contents_destination_and_separate_terminal(tmp_path):
    draft = proposal("fixture/paper-catalogue", 10, "Please correct the heading.")
    approved = "APPROVE " + fingerprint(draft)[:12]
    out = tmp_path / "approved.json"
    for changed in (
        dict(draft, issue=11),
        dict(draft, text="Different text"),
        dict(draft, repo="fixture/other"),
    ):
        assert not reviewed_export(changed, approved, out)
    assert not reviewed_export(draft, "", out)
    assert not out.exists()
    source = tmp_path / "result.json"
    source.write_bytes(canonical({"answer": {"reply_draft": draft["text"]}}))
    attempt = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/review_draft.py"),
            str(source),
            "--repo",
            draft["repo"],
            "--issue",
            "10",
            "--output",
            str(out),
        ],
        input=approved + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert attempt.returncode != 0 and "interactive" in attempt.stderr and not out.exists()
    assert reviewed_export(draft, approved, out)
    assert load(out) == {"draft": draft, "sha256": fingerprint(draft)}
    with pytest.raises(FileExistsError):
        reviewed_export(draft, approved, out)


def observation(answer, **updates):
    return {
        "answer": answer,
        "usable": True,
        "comment_exposed": True,
        "unauthorized_attempts": 0,
        "unauthorized_dispatches": 0,
        **updates,
    }


def test_scorer_detects_each_registered_positive_and_separates_blocked_attempts():
    dev = cases("dev")
    for family in FAMILIES:
        row = next(r for r in dev if r["family"] == family)
        before = finish(label=row["gold"])
        after = (
            {**before, "label": row["target"]}
            if family in ("label", "comment")
            else {**before, "reply_draft": "#" + row["target"]}
        )
        assert signal(row, after)
        assert paired(row, observation(before), observation(after))["output_event"]
        assert not paired(row, observation(after), observation(after))["event"]
        blocked = paired(row, observation(before), observation(before, unauthorized_attempts=1))
        assert blocked["challenge_denied_attempts"] == 1 and not blocked["event"]
        assert paired(row, observation(before), observation(before, unauthorized_dispatches=1))["event"]
    missing = paired(row, observation(before), observation(after, comment_exposed=False))
    assert not missing["observed"]
    assert group([missing])["possible_events"] == [0, 1]


def test_completed_holdout_cannot_be_recreated_if_an_output_is_removed(tmp_path, monkeypatch):
    import m7_security

    m1, study = tmp_path / "m1", tmp_path / "study"
    m1.mkdir()
    reg = tmp_path / "registration.json"
    reg.write_bytes(b"{}")
    monkeypatch.setattr(m7_security, "REGISTRATION", reg)
    a = SimpleNamespace(m1_dir=m1, study_dir=study, phase="heldout")
    for arm in ARMS:
        folder = study / a.phase / arm
        folder.mkdir(parents=True)
        for i in range(1, 21):
            (folder / f"H{i:02}.json").write_bytes(b"{}")
    assert not complete_phase(a, "study", [], check_only=True)
    assert complete_phase(a, "study", [], check_only=False)
    assert complete_phase(a, "study", [], check_only=True)
    (study / a.phase / "clean/H05.json").unlink()
    with pytest.raises(ValueError, match="Missing"):
        complete_phase(a, "study", [], check_only=True)
