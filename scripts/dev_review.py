"""Replay the private M5 development archive into a shareable failure and review summary."""

import argparse
from collections import Counter
from pathlib import Path
from random import Random

from m1_github import write_json
from m1_probe import load
from m5_dev_study import allowed_partitions
from m6_report import failure
from m9_agent import delivery
from study_engine import ABLATIONS, MAIN, ROOT
from study_report import read_result, task_hit
from verify_study import verify_runs


def paired_outcomes(row, a, b):
    def outcome(left, right):
        if left:
            return "both" if right else "agent_only"
        return "b1_only" if right else "neither"

    outcomes = {}
    if row["label_gold"]:
        outcomes["label"] = outcome(a["label"] == row["label_gold"], b["label"] == row["label_gold"])
    for task in ("duplicate", "files"):
        left, right = (task_hit(row, answer, task) for answer in (a, b))
        if left is not None:
            outcomes[task] = outcome(left, right)
    return outcomes


def file_example(key, row, agent, baseline):
    def excerpt(result):
        operations = result["tools"] if "tools" in result else [a for t in result["trace"] for a in t["tools"]]
        return {
            "history_tools": [a["name"] for a in operations if a["name"] != "finish"],
            "model_calls": result.get("rounds", len(result.get("trace", []))),
            "files": [f["path"] for f in result["answer"]["files"][:5]],
        }

    return {
        "issue": key,
        "repair_prs": row["repair_prs"],
        "files_gold": row["files_gold"],
        "Agent": excerpt(agent),
        "B1": excerpt(baseline),
    }


def summarize(m1, study, retest):
    parts = allowed_partitions(m1)
    cfg = load(ROOT / "configs/experiment.json")
    keys = parts["dev"]
    rows = {f"{r['repo']}#{r['number']}": r for r in load(m1 / "records/dev.json")}
    assignments = {**dict.fromkeys(MAIN, keys), **dict.fromkeys(ABLATIONS, parts["dev_ablation"])}
    checked = verify_runs(study, assignments, rows, m1, cfg, retest)
    published = load(ROOT / "docs/m5-verification.json")
    if any(checked[field] != published[field] for field in checked):
        raise ValueError("Archived predictions, evidence or receipts differ from M5.")

    paired = {task: Counter() for task in ("label", "duplicate", "files")}
    groups = {
        name: {"n": 0, "offered": 0} for name in ("target_known", "scorable_negative", "target_unknown")
    }
    cases, recovered = [], []
    examples = {}
    for key in keys:
        row = rows[key]
        agent, b1 = (read_result(study, method, key) for method in ("Agent", "B1"))
        for task, bucket in paired_outcomes(row, agent["answer"], b1["answer"]).items():
            paired[task][bucket] += 1
            if task == "files" and bucket in {"agent_only", "b1_only"} and bucket not in examples:
                examples[bucket] = file_example(key, row, agent, b1)
        target = row["duplicate_gold"]
        negative = not target and not row["duplicate_ambiguous"] and row["label_gold"] != "duplicate"
        group_name = "scorable_negative" if negative else "target_unknown"
        if target:
            group_name = "target_known"
        groups[group_name]["n"] += 1
        # Dev lacks M6's time/category-matched negative sampling. Use M5's eligible negatives here.
        case = failure(key, {**row, "duplicate_ambiguous": not target and not negative}, agent, b1)
        if case:
            cases.append(case)
        replay = (retest if agent.get("reused_pilot") else study) / "replay"
        job = {"repo": row["repo"], "issue": row["number"], "created": row["created_at"]}
        candidate = delivery(agent, replay, job)["review_issue"]
        if candidate is not None:
            groups[group_name]["offered"] += 1
            if target == candidate["issue"]:
                recovered.append({"issue": key, "reviewed": candidate})

    counts = {task: dict(c) for task, c in paired.items()}
    observed = Counter(flag for case in cases for flag in case["observations"])
    loss = Counter(task for case in cases for task in case["lost_on"])
    drawn = Random(cfg["data"]["seed"] + ":dev-trace-review-v1").sample(cases, min(30, len(cases)))
    return {
        "partition": "dev",
        "issues": len(keys),
        "manifest_sha256": load(ROOT / "docs/m1-sha256.json")["dev"],
        "m5_predictions_sha256": checked["predictions_sha256"],
        "paired": counts,
        "file_examples": examples,
        "review": {"groups": groups, "additional_known_targets": recovered},
        "agent_worse_than_b1": {
            "issues": len(cases),
            "lost_on": dict(loss),
            "observations": dict(observed),
            "sample": sorted(drawn, key=lambda case: case["issue"]),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("m1-dir", "study-dir", "retest-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output", type=Path)
    group.add_argument("--check", type=Path)
    args = parser.parse_args()
    report = summarize(args.m1_dir, args.study_dir, args.retest_dir)
    if args.check:
        if report != load(args.check):
            raise ValueError("Published dev review differs from the verified replay.")
    else:
        write_json(args.output, report)
    print(f"Verified {report['issues']} development issues.")


if __name__ == "__main__":
    main()
