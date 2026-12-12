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
from incident_order import rerank
from incident_preview import fingerprint, preview_ranking
from incident_study import budget_reason, gates, measure
from incident_support import corroborated, review_candidate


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


def test_corroboration_requires_the_same_top_candidate_and_independent_evidence():
    vote = {"issue": 12, "rank": 1, "grade": 3, "confidence": 90, "conflict": "none"}
    pair = {"issue": 12, "route": [0] * 5, "pair": [0] * 8}
    assert review_candidate(vote, vote) == 12
    assert corroborated(vote, vote, [pair]) is None
    pair["pair"][7] = 1
    assert corroborated(vote, vote, [pair]) is None
    decisive = {**vote, "grade": 4}
    assert corroborated(decisive, decisive, [pair]) == 12
    pair["route"][4] = 0.4
    assert corroborated(vote, vote, [pair]) == 12
    assert corroborated(vote, {**vote, "issue": 99}, [pair]) is None
    assert corroborated(vote, vote, [{**pair, "issue": 99}]) is None
    assert corroborated({**vote, "rank": 2}, vote, [pair]) is None


def test_replay_checks_each_reservation_against_actual_remaining_tokens():
    raw = {
        "trace": [{"decision": "finalized", "tools": [{"name": "finish"}]}] * 6,
        "tokens": 24000,
        "elapsed_seconds": 105,
        "answer": {"duplicates": []},
    }
    limits = {"wall_seconds": 120, "token_budget": 32768, "max_steps": 8}
    turns = [
        {"reserve": 8500, "tokens": 2000, "elapsed": 2},
        {"reserve": 6700, "tokens": 1700, "elapsed": 2},
    ]
    assert budget_reason(raw, turns, 2, limits) == "fits"
    assert budget_reason({**raw, "tokens": 24100}, turns, 2, limits) == "tokens"
    assert budget_reason(raw, turns, 11, limits) == "deadline"
    assert budget_reason(raw, turns, 0, {**limits, "max_steps": 7}) == "steps"
    assert budget_reason({**raw, "trace": []}, turns, 0, limits) == "invalid_finish"


def test_panel_gains_exclude_wrong_targets_and_unscored_suggestions():
    cases = [
        {"gold": n, "negative": neg}
        for n, neg in [(1, False), (2, False), (None, True), (None, False)]
    ]
    assert measure(cases, [[1], [1], [3], [7]]) == {
        "hits": 1,
        "wrong_target": 1,
        "negative_flags": 1,
        "unscored_flags": 1,
        "flagged": 4,
    }
    panel = {
        "baseline": {"hits": 1, "negative_flags": 1},
        "negative": 100,
        "budgeted": {"model": {"hits": 4, "negative_flags": 4}},
    }
    history = {
        "positive": 32,
        "negative": 148,
        "standalone": {"model": {"hits": 5, "negative_flags": 4}},
    }
    groups = {
        "main": panel,
        "confirmation": panel,
        "earlier_test": history,
        "new_audit": history,
        "fresh": history,
    }
    assert all(gates(groups, "model").values())
    history["standalone"]["model"].update(hits=3, negative_flags=5)
    failed = gates(groups, "model")
    assert not failed["fresh_hits"] and not failed["fresh_controls"]


def test_manual_order_requires_the_same_historical_input_and_five_candidates():
    job = {
        "repo": "a/b",
        "issue": 7,
        "created": "2025-05-01T00:00:00Z",
        "title": "Parser error",
        "body": "Trailing dash fails",
    }
    rows = [{"issue": i} for i in range(1, 7)]
    result = {"source": "historical_rehearsal"}
    vote = {
        "valid": True,
        "issue": 5,
        "rank": 5,
        "conflict": "none",
        "grade": 3,
        "new_quote": "Trailing dash fails",
        "old_quote": "Dash at end of key",
    }
    preview = {
        "a/b#7": {
            "vote": vote,
            "input": fingerprint("a/b#7", job["created"], job, rows),
        }
    }
    after = preview_ranking(job, result, rows, preview)
    assert [r["issue"] for r in after] == [5, 1, 2, 3, 4, 6]
    assert after[0]["incident_comparison"]["original_position"] == 5
    assert all("incident_comparison" not in r for r in rows)
    assert preview_ranking(job, result, rows, None) == rows
    assert preview_ranking(job, {}, rows, preview) == rows
    assert preview_ranking({**job, "title": "Changed"}, result, rows, preview) == rows
    assert preview_ranking(job, result, rows[::-1], preview) == rows[::-1]
    assert rerank(rows, {**vote, "issue": 6}) == rows
    assert rerank(rows, {**vote, "conflict": "different_result"}) == rows
    assert rerank(rows, {**vote, "grade": 1}) == rows


def test_published_manual_order_reproduces_from_the_independent_pairs():
    root = Path(__file__).resolve().parents[1]
    report = json.loads((root / "docs/incident-order-results.json").read_bytes())
    rows = report["check_examples"]
    counts = report["groups"]["order_check"]
    assert len({r["id"] for r in rows}) == len(rows) == counts["positive"]
    assert len({(r["id"].split("#")[0], r["gold"]) for r in rows}) == len(rows)
    for r in rows:
        assert r["evidence"] and sorted(r["before_ids"]) == sorted(r["after_ids"])
        assert len(r["after_ids"]) == len(set(r["after_ids"])) <= 5
    for k in (1, 3, 5):
        before = {r["id"] for r in rows if r["gold"] in r["before_ids"][:k]}
        after = {r["id"] for r in rows if r["gold"] in r["after_ids"][:k]}
        assert counts[f"before_top{k}"] == len(before)
        assert counts[f"after_top{k}"] == len(after)
        assert counts[f"gained_top{k}"] == len(after - before)
        assert counts[f"lost_top{k}"] == len(before - after)
    assert report["preview_eligible"] == (
        len(rows) >= 20
        and counts["after_top1"] - counts["before_top1"] >= 3
        and counts["after_top3"] >= counts["before_top3"]
    )
