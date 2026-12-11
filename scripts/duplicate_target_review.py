"""Check whether a single existing automatic target should be shown for manual review."""

import argparse
import math
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic

from duplicate_decision import prediction
from duplicate_pair_study import group_data
from duplicate_pairs import QuestionEncoder, pair_features
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from study_engine import ROOT, study_lock


def lower_bound(rows, model):
    scores = sorted(prediction(r["pair"], model) for r in rows)
    if len(scores) < 20:
        raise ValueError("The current calibration has too few readable targets.")
    return scores[math.floor(0.05 * len(scores))]


def should_review(row, model, threshold):
    if not row:
        return False
    values = row["pair"]
    return not any(values[8:11]) and prediction(values, model) < threshold


def evidence(data, phases):
    groups, inputs, _ = group_data(data, True)
    route = load(ROOT / "configs/similar-reports.json")
    output = data / "duplicate-decision/target-review"
    lock = study_lock(
        output,
        {
            "protocol": checksum(ROOT / "docs/duplicate-target-review-method.md"),
            "features": checksum(ROOT / "scripts/duplicate_pairs.py"),
            "histories": route["frozen_histories"],
        },
    )
    encoder = history = None
    active = None
    for k, sample in sorted(groups.items()):
        group = sample["phase"]
        if group not in phases:
            continue
        repo, number = k.split("#")
        n, when = int(number), sample["when"]
        feature_path = case_path(data / "duplicate-decision/features", group, k)
        feature = load(feature_path)
        historic = group in {"train", "earlier_test", "new_audit"}
        original = feature["auto"]
        target = (
            sample["gold"]
            if historic
            else (original[0] if feature["eligible"] and len(original) == 1 else None)
        )
        row = None
        if target:
            dest = case_path(output, group, k)
            if not dest.exists():
                if active != repo:
                    path = data / "m2/histories" / (repo.replace("/", "_") + ".jsonl")
                    if checksum(path) != route["frozen_histories"][repo]:
                        raise ValueError("Frozen issue history differs.")
                    history = {r["number"]: r for r in read_rows(path)}
                    active = repo
                if encoder is None:
                    encoder = QuestionEncoder(data / "m2/duplicate-verifier")
                text = inputs.get(k)
                if text is None:
                    src = history[n]
                    if src["body_since"] != when or src["created"] != when:
                        raise ValueError("Historical opening report is unavailable.")
                    text = input_text(
                        {"title": src["titles"][0][1], "body": src["body"]}
                    )
                pair = pair_features(
                    encoder,
                    history,
                    repo,
                    n,
                    when,
                    text,
                    [{"issue": target}],
                    [],
                    monotonic() + 20,
                )
                write_json(
                    dest,
                    {
                        "id": k,
                        "target": target,
                        "tag": lock,
                        "feature": checksum(feature_path),
                        "row": pair[0] if pair else None,
                    },
                )
            obj = load(dest)
            if (obj["id"], obj["target"], obj["tag"], obj["feature"]) != (
                k,
                target,
                lock,
                checksum(feature_path),
            ):
                raise ValueError("Target review receipt differs.")
            row = obj["row"]
        yield group, k, sample, original, row


def fit(data, model):
    rows = [
        (k, row) for _, k, _, _, row in evidence(data, {"train"}) if row is not None
    ]
    return {
        "threshold": lower_bound([r for _, r in rows], model),
        "calibration_targets": len(rows),
        "early_intrinsic_model": sha256(canonical(model)).hexdigest(),
        "inputs": sha256(canonical(rows)).hexdigest(),
    }


def evaluate(data, model, policy):
    if fit(data, model) != policy:
        raise ValueError("Review threshold no longer reproduces.")
    groups, demoted = {}, []
    for group, key, s, auto, row in evidence(
        data, {"earlier_test", "new_audit", "main", "confirmation", "remaining"}
    ):
        g = groups.setdefault(group, Counter())
        review = should_review(row, model, policy["threshold"])
        gold, negative = s["gold"], s["negative"]
        if group in {"earlier_test", "new_audit"}:
            g.update(
                issues=1,
                positives=int(bool(gold)),
                comparable=int(bool(row)),
                would_demote=int(review),
            )
        else:
            after = [] if review else auto
            g.update(
                issues=1,
                positive=int(bool(gold)),
                negative=int(negative),
                comparable=int(bool(row)),
                old_hits=int(bool(gold) and gold in auto),
                new_hits=int(bool(gold) and gold in after),
                old_negative_flags=int(negative and bool(auto)),
                new_negative_flags=int(negative and bool(after)),
            )
            if review:
                demoted.append(
                    {
                        "id": key,
                        "phase": group,
                        "target": auto[0],
                        "judgment": "known_negative"
                        if negative
                        else "correct"
                        if auto[0] == gold
                        else "wrong_target"
                        if gold
                        else "unknown",
                    }
                )
    panels = [groups[k] for k in ("main", "confirmation")]
    gates = {
        "preserve_correct_in_both": all(p["old_hits"] == p["new_hits"] for p in panels),
        "remove_three_negative_flags": sum(
            p["old_negative_flags"] - p["new_negative_flags"] for p in panels
        )
        >= 3,
    }
    for k in ("new_audit", "earlier_test"):
        g = groups[k]
        gates[k + "_preservation"] = (
            bool(g["comparable"]) and g["would_demote"] / g["comparable"] <= 0.10
        )
    return {
        "policy_sha256": sha256(canonical(policy)).hexdigest(),
        "groups": groups,
        "demoted": demoted,
        "gates": gates,
        "adopt": all(gates.values()),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["fit", "score", "verify"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--pair-policy", type=Path, required=True)
    p.add_argument("--policy", type=Path, required=True)
    p.add_argument("--report", type=Path)
    args = p.parse_args()
    model = load(args.pair_policy)["models"]["intrinsic"]
    if args.mode == "fit":
        result = fit(args.data, model)
        if args.policy.exists() and result != load(args.policy):
            raise ValueError("Existing review threshold differs.")
        write_json(args.policy, result)
        print("Calibrated", result)
    else:
        if not args.report:
            p.error("--report required")
        result = evaluate(args.data, model, load(args.policy))
        if args.mode == "score":
            write_json(args.report, result)
        elif result != load(args.report):
            raise ValueError("Target review report differs.")
        print("Target review", result["adopt"], result["gates"], result["groups"])
