import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m2_tools import canonical
from m3_agent import conservative
from m8_data import split_dev, verified_teacher
from m8_local import supervision
from m8_metrics import budget, choose_threshold, label_scores
from m8_protocol import completed, reference_digest
from m8_route import accept_local, candidates, route

CFG = json.loads((ROOT / "configs/cascade.json").read_bytes())
WHEN = "2026-03-01T00:00:00Z"


def test_dev_split_is_reproducible_and_purges_related_training_cases():
    keys = [f"test/repo#{i}" for i in range(1, 17)]
    rows = {k: {"repo": "test/repo", "label_gold": "bug", "duplicate_gold": None} for k in keys}
    inputs = {k: {"title": k, "body": "example"} for k in keys}
    original = split_dev(keys, rows, inputs, CFG)
    a, b = sorted(original[0])[:2]
    linked = min(original[1])
    inputs[a] = inputs[linked]
    rows[b]["duplicate_gold"] = int(a.split("#")[1])
    train, cal, drop = split_dev(keys, rows, inputs, CFG)
    assert linked in cal and {a, b} <= drop
    assert train.isdisjoint(cal) and train | cal | drop == set(keys)
    assert split_dev(list(reversed(keys)), rows, inputs, CFG) == (train, cal, drop)


def test_independent_gold_and_verified_teacher_have_separate_weights():
    target, weight = supervision({"gold": "docs", "teacher": "bug"}, CFG)
    assert weight == 1 and target[CFG["labels"].index("docs")] == 0.8
    assert sum(target) == pytest.approx(1)
    for gold, teacher, expected in ((None, "feature", 0.4), ("question", None, 1), ("bug", "bug", 1)):
        target, weight = supervision({"gold": gold, "teacher": teacher}, CFG)
        assert weight == expected and sum(target) == pytest.approx(1) and max(target) == pytest.approx(1)


def test_teacher_citations_require_observed_objects(tmp_path):
    blob = {"ok": True, "repo": "test/repo", "as_of": WHEN, "data": {"issue": 7, "ref": "issue#7"}}
    b = canonical(blob)
    digest = sha256(b).hexdigest()
    (tmp_path / "objects").mkdir()
    (tmp_path / "objects" / digest).write_bytes(b)
    answer = {
        **conservative(),
        "label": "duplicate",
        "label_confidence": 0.9,
        "duplicates": [{"issue": 7, "evidence": "issue#7"}],
        "evidence_refs": ["issue#7"],
    }
    v = {
        "answer": answer,
        "elapsed_seconds": 1,
        "ungrounded": 0,
        "trace": [
            {"decision": "tool_result", "tools": [{"result_sha256": digest}]},
            {"decision": "finalized", "tools": [{"name": "finish", "issues": []}]},
        ],
    }
    row = {"repo": "test/repo", "created_at": WHEN}
    assert verified_teacher("test/repo#8", row, v, tmp_path) == "duplicate"
    assert verified_teacher("test/repo#8", row, {**v, "ungrounded": 1}, tmp_path) is None
    with pytest.raises(ValueError, match="scope"):
        verified_teacher("else/repo#8", {**row, "repo": "else/repo"}, v, tmp_path)
    answer["duplicates"][0]["issue"] = 9
    with pytest.raises(ValueError, match="candidate"):
        verified_teacher("test/repo#8", row, v, tmp_path)


def found(with_hit=True):
    return {"ok": True, "data": {"hits": [{"issue": 4, "ref": "issue#4"}] if with_hit else []}}


def test_equality_routes_locally_and_full_agent_is_lazy():
    calls = []

    def cloud():
        calls.append("agent")
        return {"answer": {"label": "question"}}

    def search():
        calls.append("search")
        return found()

    p = {"label": "docs", "confidence": 0.8}
    out = route(p, 0.8, search, cloud)
    assert calls == ["search"] and out["result"]["answer"]["evidence_refs"] == ["issue#4"]
    assert "reply_draft" not in out["result"]["answer"]
    calls.clear()
    assert route(p, 0.9, search, cloud)["route"] == "agent" and calls == ["agent"]
    assert route({**p, "label": "duplicate"}, 0.8, lambda: found(False), cloud)["route"] == "agent"
    assert route(p, 0.7, lambda: {"ok": False}, cloud)["route"] == "agent"
    with pytest.raises(ValueError):
        candidates({"ok": True, "data": {"hits": [{"issue": 4, "ref": "issue#3"}]}})
    with pytest.raises(ValueError):
        accept_local({**p, "confidence": float("nan")}, 0.8, found())


def test_dev_threshold_preserves_macro_f1_and_considers_cloud_calls():
    data = []
    for i in range(40):
        gold = "duplicate" if i % 2 else "bug"
        easy = i < 30
        local = gold if easy else ("bug" if gold == "duplicate" else "duplicate")
        data.append(
            {
                "id": str(i),
                "gold": gold,
                "local": {"label": local, "confidence": 0.94 if easy else 0.51},
                "search": found(),
                "agent": {"label": gold, "duplicates": [], "files": []},
                "fee": 1,
                "unconfirmed_upper": 0,
            }
        )
    t, grid = choose_threshold(data, CFG)
    winner = next(g for g in grid if g["threshold"] == t)
    assert t == 0.9 and winner["escalated"] == 10 and winner["saving_fraction"] == 0.75
    assert winner["macro_f1"] == 1
    assert not next(g for g in grid if g["threshold"] == 0.5)["quality_ok"]
    assert label_scores(["bug"] * 19, ["bug"] * 19, CFG["labels"], 20)["macro_f1"] is None


def test_bootstrap_draw_can_omit_entire_classes():
    result = label_scores(["bug", "bug"], ["bug", "docs"], CFG["labels"], 0)
    assert result["macro_f1"] == pytest.approx(2 / 3)
    assert not result["classes"]["docs"]["in_macro"]
    assert result["classes"]["duplicate"]["f1"] is None
    assert label_scores([], [], CFG["labels"], 0)["macro_f1"] is None


def test_shared_uncertain_charges_have_paired_saving_bounds():
    rows = [
        {"fee": 1, "full_fee": 1, "escalated": True, "unconfirmed_upper": 2},
        {"fee": 0, "full_fee": 3, "escalated": False, "unconfirmed_upper": 4},
    ]
    rate = budget(rows)
    assert rate["saving_fraction"] == 0.75 and rate["saving_interval_unconfirmed"] == [0.5, 0.875]


def test_completed_formal_results_are_hash_bound(tmp_path, monkeypatch):
    import m8_protocol

    m1 = tmp_path / "m1"
    m1.mkdir()
    for f in ("r.json", "report.json", "time-predictions.json", "time-manifest.json"):
        (tmp_path / f).write_text("{}", encoding="utf8")
    monkeypatch.setattr(m8_protocol, "REGISTRATION", tmp_path / "r.json")
    monkeypatch.setattr(m8_protocol, "REPORT", tmp_path / "report.json")
    assert not completed(m1, tmp_path)
    assert completed(m1, tmp_path, seal=True) and completed(m1, tmp_path)
    (tmp_path / "time-predictions.json").write_text("[]", encoding="utf8")
    with pytest.raises(ValueError, match="differs"):
        completed(m1, tmp_path)


def test_reference_digest_covers_both_results_and_membership(tmp_path):
    keys = ["test/repo#2"]
    for name in ("Agent", "search"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "test_repo#2.json").write_bytes(b"{}")
    before = reference_digest(tmp_path, keys)
    (tmp_path / "search/test_repo#2.json").write_bytes(b"[]")
    assert before != reference_digest(tmp_path, keys)
    (tmp_path / "Agent/unexpected.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        reference_digest(tmp_path, keys)
