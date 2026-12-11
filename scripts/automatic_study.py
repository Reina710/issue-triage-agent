"""Freeze verification thresholds on early data, then score the already-selected policy on full cohorts."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import median

from duplicate_decision import best, calibrate, propose
from duplicate_pair_study import features_tag, group_data
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_reference import case_path
from study_engine import ROOT


def read_cases(data, phases):
    members, _, summary = group_data(data, True)
    tag = features_tag(data)
    selected = {}
    previous = load(ROOT / "configs/similar-reports.json")
    for k, s in sorted(members.items()):
        if s["phase"] not in phases:
            continue
        repo = k.split("#")[0]
        f = case_path(data / "duplicate-decision/features", s["phase"], k)
        v = load(f)
        if s["phase"] == "remaining":
            origin = checksum(case_path(data / "m5", "Agent", k))
        elif s["phase"] in {"early", "new_audit"}:
            origin = previous["frozen_histories"][repo]
        else:
            origin = checksum(
                case_path(data / "retrieval-depth/duplicates", s["phase"], k)
            )
        if (
            v["id"] != k
            or v["when"] != s["when"]
            or v["contract"] != tag
            or v["origin"] != origin
            or (s["phase"] != "early" and v["training_only"])
            or len(v["pairs"]) > 5
            or len({r["issue"] for r in v["pairs"]}) != len(v["pairs"])
        ):
            raise ValueError("Mismatched stored verification features.")
        selected.setdefault(s["phase"], []).append({**v, **s, "digest": checksum(f)})
    return selected, summary


def fit(data):
    cases, overlap = read_cases(data, {"early", "train"})
    early, cal = cases["early"], cases["train"]
    fitted = calibrate(early, cal)
    return {
        **fitted,
        "features_contract": features_tag(data),
        "decision_code": checksum(ROOT / "scripts/duplicate_decision.py"),
        "training_inputs": sha256(
            canonical([c["digest"] for c in [*early, *cal]])
        ).hexdigest(),
        "calibration_issues": len(cal),
        "calibration_negatives": sum(c["negative"] for c in cal),
        "training_issues": len(early),
        "training_positives": sum(bool(c["gold"]) for c in early),
        "training_groups_excluded": overlap["early"]["overlap_removed"],
    }


def audit_diagnosis(samples, model):
    """Decompose misses and describe the tradeoff of a hindsight cutoff. Never feed it to the policy."""
    buckets = Counter()
    correct_scores, control_scores = [], []
    case_details = {}
    for c in samples:
        pairs, gold = c["pairs"], c["gold"]
        choice, score = best(pairs, model["method"], model["models"])
        if c["negative"] and score is not None:
            control_scores.append(score)
        if not gold:
            continue
        rank = next((i for i, r in enumerate(pairs, 1) if r["issue"] == gold), None)
        if rank is None:
            bucket = "outside_five"
        elif choice != gold:
            bucket = "another_pair_first"
        else:
            bucket = "below_cutoff" if score <= model["threshold"] else "accepted"
            correct_scores.append(score)
        buckets[bucket] += 1
        if rank is not None:
            values = pairs[rank - 1]["pair"]
            buckets["both_text_views_below_0_1"] += int(max(values[:2]) < 0.1)
        case_details[c["id"]] = {
            "gold_rank": rank,
            "chosen_issue": choice,
            "choice_score": round(score, 5) if score is not None else None,
            "stage": bucket,
        }
    controls = sum(c["negative"] for c in samples)
    allowance = (3 * controls) // 100
    ordered = sorted(control_scores, reverse=True)
    floor = ordered[allowance] if len(ordered) > allowance else float("-inf")
    return {
        "counts": dict(buckets),
        "highest_correct_choice_score": round(max(correct_scores), 5)
        if correct_scores
        else None,
        "retrospective_max_correct_with_3pct_controls": sum(
            s > floor for s in correct_scores
        ),
        "controls_above_best_correct": sum(
            s > max(correct_scores) for s in control_scores
        )
        if correct_scores
        else None,
        "false_flag_allowance": allowance,
    }, case_details


def evaluate(data, model):
    if fit(data) != model:
        raise ValueError(
            "Frozen policy does not reproduce using early training and calibration."
        )
    cases, overlap = read_cases(
        data, {"earlier_test", "main", "confirmation", "remaining", "new_audit"}
    )
    extra = {
        r["id"]: r for r in load(data / "duplicate-decision/new_audit.json")["rows"]
    }
    groups = {}
    proposals = []
    new_positive = []
    diagnosis, details = audit_diagnosis(cases["new_audit"], model)
    for phase, samples in cases.items():
        s = Counter()
        times = []
        for c in samples:
            g = c["gold"]
            before = c["auto"]
            add = propose(c["pairs"], model, c["eligible"], before)
            after = [*before, *([add] if add else [])]
            if after[: len(before)] != before or len(after) > 5:
                raise ValueError("Automatic verifier displaced deployed evidence.")
            if c["eligible"] and not before:
                times.append(c["judge_seconds"])
            s.update(
                issues=1,
                positive=int(bool(g)),
                negative=int(c["negative"]),
                eligible=int(c["eligible"]),
                eligible_positive=int(c["eligible"] and bool(g)),
                eligible_top5=int(
                    bool(c["eligible"] and g and g in [r["issue"] for r in c["pairs"]])
                ),
                old_hits=int(bool(g) and g in before),
                new_hits=int(bool(g) and g in after),
                old_negatives_flagged=int(c["negative"] and bool(before)),
                new_negatives_flagged=int(c["negative"] and bool(after)),
                added=int(bool(add)),
                correct_added=int(bool(add and g == add)),
                on_wrong_target=int(bool(add and g and g != add)),
                unscored_added=int(bool(add and not g and not c["negative"])),
            )
            if add:
                proposals.append(
                    {
                        "id": c["id"],
                        "phase": phase,
                        "target": add,
                        "judgment": "hit"
                        if add == g
                        else "wrong_target"
                        if g
                        else "negative"
                        if c["negative"]
                        else "unknown",
                    }
                )
            if phase == "new_audit" and g:
                source = extra[c["id"]]
                new_positive.append(
                    {
                        "id": c["id"],
                        "gold": g,
                        "evidence": source["evidence"],
                        "suggested": add,
                        **details[c["id"]],
                    }
                )
        groups[phase] = {
            **s,
            "median_pair_seconds": round(median(times), 4) if times else None,
            "sample_hash": sha256(
                canonical([(c["id"], c["digest"]) for c in samples])
            ).hexdigest(),
        }
    panels = [groups["main"], groups["confirmation"]]
    historic, novel = groups["earlier_test"], groups["new_audit"]
    gates = {
        "both_2026_improve": all(v["new_hits"] > v["old_hits"] for v in panels),
        "at_least_three_more": sum(v["correct_added"] for v in panels) >= 3,
        "developer_false_positive_change": all(
            (v["new_negatives_flagged"] - v["old_negatives_flagged"]) / v["negative"]
            <= 0.03
            for v in panels
        ),
        "historical_hits_and_false_positives": historic["new_hits"] >= 3
        and historic["new_negatives_flagged"] / historic["negative"] <= 0.03,
        "new_audit_hits": novel["positive"] < 20 or novel["new_hits"] >= 1,
        "new_audit_false_positives": novel["negative"] < 40
        or novel["new_negatives_flagged"] / novel["negative"] <= 0.03,
    }
    return {
        "policy_sha256": sha256(canonical(model)).hexdigest(),
        "method": model["method"],
        "threshold": model["threshold"],
        "groups": groups,
        "gates": gates,
        "adopt": all(gates.values()),
        "cohort_selection": overlap,
        "posthoc_native_diagnosis": diagnosis,
        "additions": proposals,
        "new_audit_positives": new_positive,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["fit", "score", "verify"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--policy", type=Path, required=True)
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    if a.mode == "fit":
        model = fit(a.data)
        if a.policy.exists() and load(a.policy) != model:
            raise ValueError("Existing calibrated policy would change.")
        write_json(a.policy, model)
        print("Calibration", model["method"], model["threshold"], model["calibration"])
    else:
        if not a.report:
            p.error("--report required")
        result = evaluate(a.data, load(a.policy))
        if a.mode == "score":
            write_json(a.report, result)
        elif load(a.report) != result:
            raise ValueError("Automatic duplicate report differs.")
        for phase, s in result["groups"].items():
            print(
                phase,
                {
                    k: s[k]
                    for k in (
                        "positive",
                        "negative",
                        "old_hits",
                        "new_hits",
                        "old_negatives_flagged",
                        "new_negatives_flagged",
                        "on_wrong_target",
                    )
                },
            )
        print("ADOPT", result["adopt"], result["gates"])
