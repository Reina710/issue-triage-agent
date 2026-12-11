import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from duplicate_symptoms import accepted_answer, decision, make_request, shortlist
from file_delivery import cap_added_files
from m3_agent import conservative
from m3_bailian import input_bound

WHEN = "2026-06-01T06:00:00Z"
ORIGINAL = {
    "title": "Array loses the final element",
    "body": "When two arrays are merged, the final element disappears.",
}
MODEL = {"api_model": "fixed-snapshot", "temperature": 0}
POOL = [{"issue": 4, "title": "Merging two arrays drops one value", "body": "The final value is missing."}]


def response(**updates):
    args = {
        "verdict": "same",
        "slot": 1,
        "current_quote": "the final element",
        "previous_quote": "drops one value",
        **updates,
    }
    return {"calls": [{"function": {"name": "compare_reports", "arguments": json.dumps(args)}}]}


def test_pair_requires_two_displayed_quotes_and_a_real_slot():
    payload, shown = make_request(MODEL, ORIGINAL, POOL, 32768)
    assert payload["model"] == "fixed-snapshot" and input_bound(payload) + payload["max_tokens"] <= 32768
    assert decision(response(), shown, POOL) == ("same", 4)
    assert decision(response(verdict="review"), shown, POOL) == ("review", 4)
    assert decision(response(previous_quote="a missing quote"), shown, POOL) == ("invalid", None)
    assert decision(response(slot=True), shown, POOL) == ("invalid", None)
    assert decision(response(slot=2), shown, POOL) == ("invalid", None)
    assert decision(response(verdict="none", slot=0, current_quote="", previous_quote=""), shown, POOL) == (
        "none",
        None,
    )
    assert make_request(MODEL, ORIGINAL, POOL, 500) == (None, None)


def test_shortlist_filters_same_issue_later_items_and_misowned_refs():
    row = {"issue": 4, "created_at": "2026-01-01T00:00:00Z", "title": "Merging two arrays", "ref": "issue#4"}
    data = {
        "hits": [
            row,
            {**row, "issue": 6, "ref": "issue#6"},
            {**row, "issue": 7, "ref": "issue#7", "created_at": WHEN},
            {**row, "issue": 8, "ref": "issue#10"},
        ]
    }
    assert [r["issue"] for r in shortlist([], data, [7, 8], 6, WHEN)] == [4]


def test_adjudication_keeps_existing_duplicate_and_requires_owner():
    answer = {
        **conservative(),
        "label": "bug",
        "duplicates": [{"issue": 2, "evidence": "issue#2"}],
        "evidence_refs": ["issue#2"],
    }
    base = {"answer": answer}
    refs = {"issue#2": (2, None), "issue#4": (4, None)}
    result = accepted_answer(base, {"issue": 4, "reason": "same"}, refs, WHEN, "example/project")
    assert [d["issue"] for d in result["duplicates"]] == [2, 4]
    assert result["label"] == "bug"
    assert accepted_answer(base, {"issue": 4, "reason": "review"}, refs, WHEN, "example/project") is answer
    with pytest.raises(ValueError):
        accepted_answer(
            base, {"issue": 4, "reason": "same"}, {"issue#4": (14, None)}, WHEN, "example/project"
        )


def test_cap_only_limits_fallback_and_keeps_original_verified_optional_references():
    original = {**conservative(), "evidence_refs": ["src/b.py:1-2", "issue#4"]}
    a = {"path": "src/a.py", "evidence": "src/a.py:2-3"}
    b = {"path": "src/b.py", "evidence": "src/b.py:1-2"}
    enhanced = {**original, "files": [a, b], "evidence_refs": [a["evidence"], b["evidence"], "issue#4"]}
    result = cap_added_files(original, enhanced, 1)
    assert result["files"] == [a]
    assert set(result["evidence_refs"]) == {a["evidence"], b["evidence"], "issue#4"}
    assert len(result["evidence_refs"]) == 3
    assert cap_added_files(enhanced, enhanced, 1) is enhanced
