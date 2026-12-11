import sys
from pathlib import Path
from time import monotonic

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from duplicate_decision import best, fit_binary, folds, prediction, propose
from duplicate_pairs import pair_features
from duplicate_target_review import lower_bound, should_review


def test_pair_encoder_only_receives_text_that_predates_the_issue():
    when = "2025-02-01T00:00:00Z"
    past = "2024-01-01T00:00:00Z"
    history = {
        1: {
            "created": past,
            "titles": [[past, "Old title"], [when, "Edited title"]],
            "body_since": when,
            "body": "Added after opening",
        },
        2: {
            "created": when,
            "titles": [[when, "Simultaneous issue"]],
            "body_since": when,
            "body": "",
        },
        3: {
            "created": past,
            "titles": [[past, "Self"]],
            "body_since": past,
            "body": "",
        },
        4: {
            "created": past,
            "titles": [[past, "Earlier report"]],
            "body_since": past,
            "body": "Original symptom",
        },
    }
    seen = []

    class Encoder:
        def scores(self, query, targets, deadline):
            seen.append(targets)
            return [0] * len(targets)

    pairs = pair_features(
        Encoder(),
        history,
        "org/repo",
        3,
        when,
        {"title": "New question", "body": ""},
        [{"issue": n} for n in history],
        [],
        monotonic() + 10,
    )
    assert [p["issue"] for p in pairs] == [1, 4]
    assert seen[0] == ["Old title", "Earlier report"]
    assert "Original symptom" in seen[1][1]
    assert all(
        term not in str(seen)
        for term in ("Edited title", "Added after opening", "Simultaneous", "Self")
    )


def test_decision_can_select_second_candidate_and_abstains_at_the_exact_cutoff():
    def row(n, value):
        return {"issue": n, "pair": [value, value, value, *([0] * 8)]}

    rows = [row(6, 0.6), row(12, 0.92), row(15, 0.5)]
    winner, score = best(rows, "semantic", {})
    model = {"method": "semantic", "models": {}, "threshold": score}
    assert winner == 12 and propose(rows, model, True, []) is None
    model["threshold"] -= 0.01
    assert propose(rows, model, True, []) == 12
    assert propose(rows, model, False, []) is None
    assert propose(rows, model, True, [6]) is None
    assert propose([], model, True, []) is None


def test_training_relations_stay_together_and_small_binary_model_separates():
    rows = [
        {"id": f"org/repo#{n}", "gold": target}
        for n, target in [(21, 10), (22, 10), (45, 21), (10, None)]
    ]
    assert len(set(folds(rows))) == 1
    model = fit_binary([([v], v > 0) for v in [-2, -1, 1, 2]])
    assert prediction([-1], model) < 0.5 < prediction([1], model)
    with pytest.raises(ValueError, match="Both matched and unmatched"):
        fit_binary([([1], True)])


def test_review_of_an_existing_target_uses_a_strict_floor_and_preserves_direct_evidence():
    model = {"center": [0] * 11, "scale": [1] * 11, "coef": [0, 1, *([0] * 10)]}
    rows = [{"pair": [n / 40, *([0] * 10)]} for n in range(40)]
    floor = lower_bound(rows, model)
    assert should_review(rows[1], model, floor)
    assert not should_review(rows[2], model, floor)
    assert not should_review(None, model, floor)
    for i in (8, 9, 10):
        v = list(rows[0]["pair"])
        v[i] = 1.0
        assert not should_review({"pair": v}, model, floor)
