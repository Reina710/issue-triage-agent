import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from incident_judge import (
    calibrate,
    challenger,
    decide,
    ordering,
    prepare,
    request,
    verdict,
)


def test_blinding_and_temporal_evidence_include_only_previous_text():
    when = "2025-03-02T00:00:00Z"
    early = "2024-03-02T00:00:00Z"
    hist = {
        1: {
            "created": early,
            "titles": [
                [early, "Token parser drops dashed field"],
                [when, "Later title"],
            ],
            "body_since": when,
            "body": "Later retelling",
            "comments": [
                [early, early, "The lexer split the field at a dash."],
                [early, when, "Afterwards we fixed the later case."],
                [when, when, "New comment after the report."],
            ],
        },
        2: {
            "created": when,
            "titles": [[when, "Simultaneous"]],
            "body_since": when,
            "body": "",
            "comments": [],
        },
    }
    new, old = prepare(
        hist,
        2,
        when,
        {"title": "Token parser failure #31", "body": "A dashed field cannot be read."},
        [1, 2],
    )
    assert list(old) == [1] and "#31" not in new["title"]
    assert old[1]["earlier_discussion"] == ["The lexer split the field at a dash."]
    payload = request({"api_model": "frozen", "temperature": 0}, new, old, [1], 2)
    text = payload["messages"][1]["content"]
    assert (
        "Later" not in text and "Afterwards" not in text and "Simultaneous" not in text
    )
    packet = json.loads(text)
    assert set(packet) == {"incoming_report", "older_reports"}
    assert set(packet["older_reports"]) == {"A"}
    assert ordering("k", 1, [9, 7, 2]) == ordering("k", 1, [2, 9, 7])


def test_second_judgment_must_independently_choose_the_same_verified_target():
    new = {"title": "Parser drops dashed field", "account": ""}
    old = {
        11: {"title": "Dashed field disappears", "account": ""},
        13: {"title": "Another parser error", "account": ""},
    }
    args = {
        "best_previous": "A",
        "runner_up": "B",
        "grade": 4,
        "confidence": 94,
        "conflict": "none",
        "new_line": 1,
        "old_line": 1,
    }

    def read(a):
        return verdict(
            {
                "calls": [
                    {
                        "function": {
                            "name": "compare_incidents",
                            "arguments": json.dumps(a),
                        }
                    }
                ]
            },
            new,
            old,
            [11, 13],
            1,
        )

    a = read(args)
    assert a["new_quote"] == new["title"] and a["old_quote"] == old[11]["title"]
    assert set(challenger("k", old, a)) == {11, 13}
    rule = {"sum_grade": 7, "confidence": 90, "support": "any", "max_rank": 5}
    assert decide(a, a, rule) == 11
    assert decide(a, {**a, "issue": 13}, rule) is None
    assert decide(a, {**a, "conflict": "different_result"}, rule) is None
    assert not read({**args, "old_line": 2})["valid"]
    assert not read({**args, "best_previous": True})["valid"]
    assert not read({**args, "best_previous": "N"})["valid"]
    assert decide(a, a, {**rule, "support": "signature"}) is None
    cases = [{"a": a, "b": a, "negative": False, "gold": 11}] + [
        {"a": a, "b": {**a, "confidence": 70}, "negative": True, "gold": None}
        for _ in range(3)
    ]
    fit = calibrate(cases)
    assert fit["hits"] == 1 and fit["false_positive"] == 0
    assert calibrate(cases[1:])["rule"] is None
