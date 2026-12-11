"""Fit a small pairwise ranker on earlier maintainer-confirmed duplicate pairs only."""

import math

import numpy as np
from similar_reports import confidence


def features(row):
    title, body, cosine, title_rank, body_rank, repro, symbol = row["features"]
    return [
        title,
        body,
        cosine,
        title_rank,
        body_rank,
        float(repro),
        float(symbol),
        min(title_rank, body_rank),
        title * body,
        row["fusion"],
    ]


def fit(pairs):
    differences = []
    for ranked, target in pairs:
        if not target:
            continue
        matched = next((r for r in ranked if r["issue"] == target), None)
        if matched is None:
            continue
        hard = [r for r in ranked if r["issue"] != target][:8]
        for other in hard:
            differences.append(np.subtract(features(matched), features(other)))
    if not differences:
        return [0.0] * 10
    x = np.array(differences)
    w = np.zeros(x.shape[1])
    for _ in range(35):
        miss = 1 / (1 + np.exp(np.clip(x @ w, -30, 30)))
        gradient = 0.045 * w - x.T @ miss / len(x)
        hessian = 0.045 * np.eye(len(w)) + (x.T * (miss * (1 - miss))) @ x / len(x)
        step = np.linalg.solve(hessian, gradient)
        w -= step
        if np.max(abs(step)) < 1e-7:
            break
    return w.round(8).tolist()


def order(rows, method, weights):
    if method == "title":
        return sorted((r for r in rows if r["title_rank"]), key=lambda r: r["title_rank"])
    if method == "fusion":
        return list(rows)
    if method != "pairwise":
        raise ValueError("Unknown report ranker.")
    return sorted(
        rows,
        key=lambda r: (
            -sum(w * x for w, x in zip(weights, features(r), strict=True)),
            -r["fusion"],
            r["issue"],
        ),
    )


def auto_score(rows):
    if not rows:
        return 0.0
    # The candidate may have been reranked. Cap the fusion margin below at zero.
    return max(0.0, confidence([rows[0], *sorted(rows[1:], key=lambda r: -r["fusion"])]))


def calibrate(pairs):
    weights = fit(pairs)
    wins = {}
    for method in ("title", "fusion", "pairwise"):
        top1 = top3 = 0
        for candidates, gold in pairs:
            if not gold:
                continue
            ids = [r["issue"] for r in order(candidates, method, weights)[:3]]
            top1 += bool(ids and ids[0] == gold)
            top3 += gold in ids
        wins[method] = (top3, top1)
    selected = max(wins, key=wins.get)
    scored = [(order(r, selected, weights), g) for r, g in pairs]
    scores = sorted((auto_score(r) for r, g in scored if not g), reverse=True)
    if not scores:
        raise ValueError("Training controls are required.")
    threshold = scores[min(len(scores) - 1, math.floor(0.02 * len(scores)))]
    useful = any(r and g == r[0]["issue"] and auto_score(r) > threshold for r, g in scored)
    return {
        "method": selected,
        "weights": weights,
        "threshold": threshold,
        "train_auto_enabled": useful,
        "train_methods": wins,
    }


def visible_candidates(original, ranked):
    already = list(dict.fromkeys(original))
    available = max(0, min(3, 5 - len(already)))
    return [r for r in ranked if r["issue"] not in already][:available]
