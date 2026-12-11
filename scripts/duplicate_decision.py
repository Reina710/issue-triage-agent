"""Learn whether a retrieved issue is the same report; calibrate abstention on later, disjoint controls."""

import math
from hashlib import sha256

import numpy as np

from duplicate_pairs import sigmoid


def fit_binary(examples):
    x = np.asarray([v for v, _ in examples], dtype=float)
    y = np.asarray([bool(y) for _, y in examples], dtype=float)
    if not len(x) or not (0 < y.sum() < len(y)):
        raise ValueError("Both matched and unmatched historical pairs are required.")
    center = x.mean(axis=0)
    scale = np.maximum(x.std(axis=0), 0.14)
    z = np.column_stack([np.ones(len(x)), np.clip((x - center) / scale, -5, 5)])
    mass = np.where(y, 0.5 / y.sum(), 0.5 / (len(y) - y.sum()))
    coef = np.zeros(z.shape[1])
    penalty = np.diag([1e-5, *([0.08] * (z.shape[1] - 1))])
    for _ in range(30):
        prob = 1 / (1 + np.exp(np.clip(-(z @ coef), -35, 35)))
        grad = z.T @ (mass * (prob - y)) + penalty @ coef
        hess = (z.T * (mass * prob * (1 - prob))) @ z + penalty
        delta = np.linalg.solve(hess, grad)
        coef -= delta
        if np.max(abs(delta)) < 1e-7:
            break
    return {
        "center": center.round(9).tolist(),
        "scale": scale.round(9).tolist(),
        "coef": coef.round(9).tolist(),
    }


def prediction(v, model):
    z = [
        max(-5, min(5, (w - c) / s))
        for w, c, s in zip(v, model["center"], model["scale"], strict=True)
    ]
    return sigmoid(
        model["coef"][0] + sum(a * b for a, b in zip(z, model["coef"][1:], strict=True))
    )


def training_pairs(cases):
    return [
        (r["pair"], r["issue"] == c["gold"])
        for c in cases
        for r in c["pairs"] + c["training_only"]
    ]


def context(rows, inner):
    probabilities = [prediction(r["pair"], inner) for r in rows]
    result = []
    for i, (r, p) in enumerate(zip(rows, probabilities, strict=True)):
        others = probabilities[:i] + probabilities[i + 1 :]
        features = r["pair"]
        route = r["route"]
        rank = 1 / math.sqrt(i + 1)
        result.append(
            [
                p,
                p - max(others, default=0),
                rank,
                r["prior"] / 4,
                features[0],
                features[1],
                max(features[7:11]),
                features[5],
                route[4],
                route[6],
                route[7],
                route[9],
                route[10],
                route[11],
            ]
        )
    return result


def folds(cases):
    parent = {}

    def root(k):
        parent.setdefault(k, k)
        while k != parent[k]:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for c in cases:
        if c["gold"]:
            target = c["id"].split("#")[0] + "#" + str(c["gold"])
            parent[root(c["id"])] = root(target)
    return [
        int.from_bytes(
            sha256(("duplicate-verifier/fold/" + root(c["id"])).encode()).digest()[:4],
            "big",
        )
        % 5
        for c in cases
    ]


def learn(early):
    idx = folds(early)
    stage_two = []
    for fold in range(5):
        a = fit_binary(
            training_pairs([c for c, i in zip(early, idx, strict=True) if i != fold])
        )
        for c, i in zip(early, idx, strict=True):
            if i == fold:
                stage_two.extend(
                    (v, r["issue"] == c["gold"])
                    for v, r in zip(context(c["pairs"], a), c["pairs"], strict=True)
                )
    return {
        "intrinsic": fit_binary(training_pairs(early)),
        "context": fit_binary(stage_two),
    }


def best(rows, method, model):
    if not rows:
        return None, None
    if method == "prior":
        value = rows[0]["prior"]
        return rows[0]["issue"], value + 0.65 * (
            value - (rows[1]["prior"] if len(rows) > 1 else value)
        )
    if method == "semantic":
        vals = [
            0.58 * v[0]
            + 0.42 * v[1]
            + 0.10 * v[6]
            + 0.16 * v[7]
            + 0.18 * v[8]
            + 0.08 * v[10]
            for v in (r["pair"] for r in rows)
        ]
    elif method == "intrinsic":
        vals = [prediction(r["pair"], model["intrinsic"]) for r in rows]
    elif method == "verified":
        vals = [
            prediction(v, model["context"]) for v in context(rows, model["intrinsic"])
        ]
    else:
        raise ValueError("Unknown duplicate decision method.")
    order = sorted(range(len(rows)), key=lambda i: (-vals[i], i))
    win = order[0]
    margin = vals[win] - vals[order[1]] if len(order) > 1 else 0
    return rows[win]["issue"], vals[win] + 0.20 * margin


def calibrate(early, calibration):
    model = learn(early)
    choices = {}
    for method in ("prior", "semantic", "intrinsic", "verified"):
        scores = [(c, *best(c["pairs"], method, model)) for c in calibration]
        neg = sorted(
            (s for c, n, s in scores if c["negative"] and s is not None), reverse=True
        )
        allowance = math.floor(0.02 * sum(c["negative"] for c in calibration))
        if len(neg) <= allowance:
            raise ValueError("Insufficient calibration controls.")
        threshold = neg[allowance]
        selected = [(c, n) for c, n, s in scores if s is not None and s > threshold]
        choices[method] = {
            "threshold": threshold,
            "hits": sum(c["gold"] == n for c, n in selected),
            "wrong_target": sum(
                bool(c["gold"]) and c["gold"] != n for c, n in selected
            ),
            "false_positive": sum(c["negative"] for c, n in selected),
        }
    chosen = max(
        choices,
        key=lambda name: (
            choices[name]["hits"],
            -choices[name]["wrong_target"],
            -choices[name]["false_positive"],
        ),
    )
    return {
        "method": chosen,
        "threshold": choices[chosen]["threshold"],
        "models": model,
        "calibration": choices,
    }


def propose(candidate_rows, policy, eligible, original):
    if not eligible or original:
        return None
    n, score = best(candidate_rows, policy["method"], policy["models"])
    return n if score is not None and score > policy["threshold"] else None
