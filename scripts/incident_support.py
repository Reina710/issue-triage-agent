"""Independent corroboration and review-only controls for the blinded comparison."""

from incident_judge import decide


REVIEW = {"sum_grade": 6, "confidence": 80, "support": "any", "max_rank": 1}


def review_candidate(a, b):
    if a["grade"] < 3:
        return None
    return decide(a, b, REVIEW)


def corroborated(a, b, pairs):
    candidate = review_candidate(a, b)
    if not candidate or not pairs or pairs[0]["issue"] != candidate:
        return None
    # history_routes.extract stores the support of earlier, linked duplicate reports.
    # duplicate_pairs.pair_features records a shared exception name or error code.
    row = pairs[0]
    historical_link = row["route"][4] > 0
    same_error = bool(row["pair"][7])
    if historical_link or (same_error and a["grade"] == b["grade"] == 4):
        return candidate
    return None
