"""Pair local probabilities with observed full-Agent decisions, evidence and confirmed token receipts."""

import sqlite3
from collections import Counter
from contextlib import closing
from hashlib import sha256
from math import isclose, isfinite
from random import Random
from statistics import quantiles

from m1_probe import hit_rate_intervals, load
from m2_tools import canonical
from m3_agent import FINISH_VALIDATOR, evidence_from
from m3_pilot import checksum
from m6_report import class_intervals
from m8_data import SETTINGS, read_rows
from m8_reference import case_path
from m8_route import local_answer, route
from pilot_billing import unconfirmed
from study_engine import ROOT
from study_report import at_deadline, bill


def audit_evidence(folder, raw, key, when):
    refs = {}
    for event in raw["trace"]:
        for action in event["tools"]:
            sha = action.get("result_sha256")
            if not sha:
                continue
            path = folder / "replay/objects" / sha
            if checksum(path) != sha:
                raise ValueError("Full-Agent tool bytes changed.")
            blob = load(path)
            if blob.get("ok") and (blob["repo"] != key.split("#")[0] or blob["as_of"] != when):
                raise ValueError("Full-Agent evidence does not belong to the case.")
            refs.update(evidence_from(blob))
    answer = raw["answer"]
    if not FINISH_VALIDATOR.is_valid({"as_of": when, **answer}) or set(answer["evidence_refs"]) - refs.keys():
        raise ValueError("Full-Agent output lacks a valid observed reference.")
    for field, owner, pos in (("duplicates", "issue", 0), ("files", "path", 1)):
        if any(refs.get(x["evidence"], (None, None))[pos] != x[owner] for x in answer[field]):
            raise ValueError("Full-Agent candidate has a different evidence owner.")


def observations(phase, folder, m1):
    cfg = load(ROOT / "configs/experiment.json")
    settings = load(SETTINGS)
    gold_file = folder / f"{phase}-gold.jsonl"
    manifest = load(folder / ("data-manifest.json" if phase == "calibration" else "time-manifest.json"))
    if checksum(gold_file) != manifest[f"{phase}_keys_sha256"]:
        raise ValueError("Comparison labels changed.")
    gold = read_rows(gold_file)
    pred = load(folder / f"{phase}-predictions.json")
    keys = [r["id"] for r in gold]
    rows = pred["predictions"]
    source = folder / "reference" / phase
    lock = load(source / "run-contract.json")
    if (
        len(set(keys)) != len(keys)
        or [r["id"] for r in rows] != keys
        or pred["input_sha256"] != checksum(folder / f"{phase}-inputs.jsonl")
        or lock["contract"]["inputs"] != pred["input_sha256"]
        or lock["contract"]["model"] != cfg["model"]
        or lock["contract"]["runner"] != cfg["runner"]
        or sha256(canonical(lock["contract"])).hexdigest() != lock["hash"]
        or pred["adapter_sha256"] != load(folder / "training.json")["adapter_sha256"]
    ):
        raise ValueError("Incomplete, mismatched or repeated comparison cases.")
    for part in ("Agent", "search"):
        if {p.name for p in (source / part).glob("*.json")} != {k.replace("/", "_") + ".json" for k in keys}:
            raise ValueError("Extra or absent reference result.")
    data, digests = [], {}
    with closing(
        sqlite3.connect((m1 / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for row, prediction in zip(gold, rows, strict=True):
            key, when = row["id"], row["as_of"]
            probs = prediction["probabilities"]
            if (
                len(probs) != len(settings["labels"])
                or any(not isfinite(p) or not 0 <= p <= 1 for p in probs)
                or not isclose(sum(probs), 1, abs_tol=1e-5)
                or max(probs) != prediction["confidence"]
                or settings["labels"][probs.index(max(probs))] != prediction["label"]
            ):
                raise ValueError("Invalid six-class score vector.")
            ap, sp = (case_path(source, k, key) for k in ("Agent", "search"))
            raw, found = load(ap), load(sp)
            if raw["billed_run"] != f"m8/{lock['hash']}/Agent/{key}" or (
                found.get("ok") and (found["repo"] != key.split("#")[0] or found["as_of"] != when)
            ):
                raise ValueError("Reference or search identity differs.")
            audit_evidence(source, raw, key, when)
            agent = at_deadline(raw, cfg["runner"]["wall_seconds"])
            fee = bill(db, cfg["model"], raw)
            missing, upper = unconfirmed(db, raw["billed_run"])
            data.append(
                {
                    **row,
                    "local": prediction,
                    "search": found,
                    "agent": agent["answer"],
                    "agent_seconds": agent["elapsed_seconds"],
                    "fee": fee,
                    "unconfirmed": missing,
                    "unconfirmed_upper": upper,
                    "calls": raw.get("rounds", len(raw["trace"])),
                }
            )
            digests[key] = [checksum(ap), checksum(sp)]
    return data, sha256(canonical(digests)).hexdigest()


def label_scores(golds, predicted, labels, min_support):
    matrix = Counter((g, p) for g, p in zip(golds, predicted, strict=True) if g is not None)
    records = {}
    for label in labels:
        support = sum(n for (g, _), n in matrix.items() if g == label)
        guessed = sum(n for (_, p), n in matrix.items() if p == label)
        tp = matrix[label, label]
        records[label] = {
            "gold": support,
            "predicted": guessed,
            "correct": tp,
            "f1": 2 * tp / (support + guessed) if support + guessed else None,
            "in_macro": support > 0 and support >= min_support,
        }
    vals = [v["f1"] for v in records.values() if v["in_macro"]]
    return {
        "classes": records,
        "macro_f1": sum(vals) / len(vals) if vals else None,
        "correct": sum(v["correct"] for v in records.values()),
        "n": sum(matrix.values()),
    }


def delivered(case, mode, threshold):
    if mode == "agent":
        return False, case["agent"]
    if mode == "local":
        return True, local_answer(case["local"], case["search"])
    if mode != "cascade":
        raise ValueError("Unknown comparison mode.")
    out = route(case["local"], threshold, lambda: case["search"], lambda: {"answer": case["agent"]})
    return out["route"] == "local", out["result"]["answer"]


def policy(data, mode, threshold, cfg):
    chosen = []
    for r in data:
        direct, answer = delivered(r, mode, threshold)
        label, dup, paths = answer["label"], answer["duplicates"], answer.get("files", [])
        chosen.append(
            {
                "id": r["id"],
                "gold": r["gold"],
                "label": label,
                "escalated": not direct,
                "fee": 0 if direct else r["fee"],
                "full_fee": r["fee"],
                "unconfirmed_upper": r["unconfirmed_upper"],
                "positive_hit": any(x["issue"] == r["duplicate_gold"] for x in dup)
                if r.get("duplicate_gold")
                else None,
                "negative_flag": bool(dup) if r.get("negative") else None,
                "file_hit": bool(set(r["files_gold"]) & {x["path"] for x in paths})
                if r.get("files_gold")
                else None,
            }
        )
    label = label_scores(
        [r["gold"] for r in chosen], [r["label"] for r in chosen], cfg["labels"], cfg["min_class_support"]
    )
    return chosen, label


def budget(rows):
    total = sum(r["full_fee"] for r in rows)
    spent = sum(r["fee"] for r in rows)
    escalated_upper = sum(r["unconfirmed_upper"] for r in rows if r["escalated"])
    local_upper = sum(r["unconfirmed_upper"] for r in rows if not r["escalated"])
    return {
        "before_coupon_cny": round(spent, 9),
        "mean_cny": round(spent / len(rows), 9),
        "saving_fraction": 1 - spent / total if total else None,
        "saving_interval_unconfirmed": [
            1 - (spent + escalated_upper) / (total + escalated_upper),
            1 - spent / (total + local_upper),
        ]
        if total
        else [None, None],
    }


def choose_threshold(data, cfg):
    _, baseline = policy(data, "agent", None, cfg)
    if baseline["macro_f1"] is None:
        raise ValueError("Development calibration has no supported label class.")
    grid = []
    for t in [*cfg["thresholds"], None]:
        choices, label = policy(data, "cascade", t, cfg)
        money = budget(choices)
        loss = baseline["macro_f1"] - label["macro_f1"]
        grid.append(
            {
                "threshold": t,
                "macro_f1": label["macro_f1"],
                "loss": loss,
                "escalated": sum(x["escalated"] for x in choices),
                **money,
                "quality_ok": loss <= cfg["max_macro_f1_loss"] + 1e-12,
            }
        )
    qualified = [g for g in grid if g["quality_ok"]]
    winner = max(
        qualified,
        key=lambda g: (
            g["saving_interval_unconfirmed"][0],
            g["macro_f1"],
            2 if g["threshold"] is None else g["threshold"],
        ),
    )
    return winner["threshold"], grid


def binary(values, seed):
    values = [int(v) for v in values if v is not None]
    return {
        "count": sum(values),
        "n": len(values),
        "rate": sum(values) / len(values) if values else None,
        **(hit_rate_intervals(values, seed) if values else {"wilson_95": None, "issue_bootstrap_95": None}),
    }


def comparison(data, threshold, cfg):
    report, by_mode = {}, {}
    for name in ("agent", "local", "cascade"):
        rows, label = policy(data, name, threshold, cfg)
        by_mode[name] = rows
        label["issue_bootstrap_95"] = class_intervals(
            [(r["gold"], r["label"]) for r in rows if r["gold"] is not None],
            cfg["labels"],
            {c for c, v in label["classes"].items() if v["in_macro"]},
            cfg["seed"],
        )
        report[name] = {
            "label": label,
            "cost": budget(rows),
            "upgrades": binary([r["escalated"] for r in rows], cfg["seed"]),
            "accuracy": binary(
                [r["label"] == r["gold"] if r["gold"] is not None else None for r in rows], cfg["seed"]
            ),
            **{
                k: binary([r[k] for r in rows], cfg["seed"])
                for k in ("positive_hit", "negative_flag", "file_hit")
            },
        }
    supported = [k for k, v in report["agent"]["label"]["classes"].items() if v["in_macro"]]
    rng = Random(cfg["seed"])
    deltas, savings = [], []
    baseline, cascade = by_mode["agent"], by_mode["cascade"]

    def macro(rows, sample_indices):
        table = label_scores(
            [rows[i]["gold"] for i in sample_indices],
            [rows[i]["label"] for i in sample_indices],
            cfg["labels"],
            0,
        )["classes"]
        return sum(table[c]["f1"] or 0 for c in supported) / len(supported)

    for _ in range(2000):
        idx = rng.choices(range(len(data)), k=len(data))
        cash = sum(baseline[i]["fee"] for i in idx)
        if cash:
            savings.append(1 - sum(cascade[i]["fee"] for i in idx) / cash)
        if supported:
            deltas.append(macro(cascade, idx) - macro(baseline, idx))

    def interval(values):
        if not values:
            return None
        q = quantiles(values, n=40, method="inclusive")
        return [round(q[0], 6), round(q[-1], 6)]

    return {
        "methods": report,
        "paired_delta_f1_bootstrap_95": interval(deltas),
        "paired_saving_bootstrap_95": interval(savings),
        "issues": [
            {
                "id": r["id"],
                "label_gold": r["gold"],
                "agent_label": baseline[i]["label"],
                "local_label": r["local"]["label"],
                "confidence": r["local"]["confidence"],
                "upgraded": cascade[i]["escalated"],
                "cascade_label": cascade[i]["label"],
            }
            for i, r in enumerate(data)
        ],
        "reference_calls": sum(r["calls"] for r in data),
        "unconfirmed_requests": sum(r["unconfirmed"] for r in data),
        "reference_unconfirmed_upper_cny": round(sum(r["unconfirmed_upper"] for r in data), 9),
        "mean_warm_local_seconds": sum(r["local"]["seconds"] for r in data) / len(data),
    }
