"""Replay stronger historical duplicate retrieval and compare against the deployed equal-size list."""

import argparse
import math
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import monotonic

from history_routes import EarlierLinks, confidence, extract, ranked, weights_for
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from pair_encoder import PairEncoder
from similar_rank import order, visible_candidates
from similar_study import members
from study_engine import ROOT, study_lock


def paths(a):
    return argparse.Namespace(
        m1_dir=a.data / "m1",
        m2_dir=a.data / "m2",
        m8_dir=a.data / "m8",
        quality_dir=a.data / "candidate-quality",
        work_dir=a.data / "similar-reports",
    )


def collect(a, m):
    _, inputs, labels, hist, _ = members(m)
    policy = load(ROOT / "configs/similar-reports.json")
    # The baseline weights and raw rankings were already locked before this experiment.
    baseline = policy.get("baseline_weights", policy["weights"])
    contract = {
        n: checksum(ROOT / p)
        for n, p in (
            ("method", "docs/history-ranking-method.md"),
            ("routes", "scripts/history_routes.py"),
            ("cross", "scripts/pair_encoder.py"),
        )
    }
    contract["histories"] = hist["histories"]
    contract["baseline"] = baseline
    contract["members"] = sha256(canonical(sorted(labels))).hexdigest()
    directory = a.data / "retrieval-depth" / "duplicates"
    tag = study_lock(directory, contract)
    model = PairEncoder(m.m2_dir / "issue-reranker")
    with closing(Encoder(m.m2_dir / "bge")) as enc:
        for repo, expected in sorted(hist["histories"].items()):
            path = m.m2_dir / "histories" / (repo.replace("/", "_") + ".jsonl")
            if checksum(path) != expected:
                raise ValueError("Frozen corpus differs.")
            issues = IssueIndex(read_rows(path), enc)
            graph = EarlierLinks(issues.rows, repo)
            count = 0
            for key, (phase, when, _, _) in sorted(labels.items()):
                name, num = key.split("#")
                if name != repo:
                    continue
                dest = case_path(directory, phase, key)
                old = case_path(m.work_dir / "rankings", phase, key)
                if dest.exists():
                    existing = load(dest)
                    if existing["contract"] != tag or existing["baseline"] != checksum(
                        old
                    ):
                        raise ValueError("Cached candidate contract differs.")
                    continue
                record = load(old)
                n = int(num)
                initial = inputs.get(key)
                if initial is None:
                    row = issues.rows[n]
                    if row["created"] != when or row["body_since"] != when:
                        raise ValueError("Historical initial report is unavailable.")
                    initial = input_text(
                        {"title": row["titles"][0][1], "body": row["body"]}
                    )
                started = monotonic()
                features = extract(
                    issues,
                    graph,
                    model,
                    n,
                    when,
                    initial,
                    record["ranked"],
                    baseline,
                    started + 60,
                )
                compact = [
                    {
                        k: r[k]
                        for k in (
                            "issue",
                            "depth",
                            "history_link",
                            "mentioned",
                            "semantic_scored",
                        )
                    }
                    for r in features
                ]
                write_json(
                    dest,
                    {
                        "id": key,
                        "contract": tag,
                        "baseline": checksum(old),
                        "rows": compact,
                        "seconds": round(monotonic() - started, 5),
                    },
                )
                count += 1
                if count % 50 == 0:
                    print(repo, count, "queries persisted", flush=True)
            print(repo, "complete", count, flush=True)


def study(a, m):
    _, _, gold, _, _ = members(m)
    policy = load(ROOT / "configs/similar-reports.json")
    old_weights = policy.get("baseline_weights", policy["weights"])
    root = a.data / "retrieval-depth" / "duplicates"
    lock = load(root / "run-contract.json")
    tag = sha256(canonical(lock["contract"])).hexdigest()
    if (
        tag != lock["hash"]
        or lock["contract"]["routes"] != checksum(ROOT / "scripts/history_routes.py")
        or lock["contract"]["cross"] != checksum(ROOT / "scripts/pair_encoder.py")
    ):
        raise ValueError("Ranking model or recorded contract differs.")
    cases = defaultdict(list)
    for key, (phase, when, g, negative) in sorted(gold.items()):
        dest = case_path(m.work_dir / "rankings", phase, key)
        source = load(dest)
        data = load(case_path(root, phase, key))
        if (
            data["id"] != key
            or data["contract"] != tag
            or checksum(dest) != data["baseline"]
        ):
            raise ValueError("Inconsistent routing study inputs.")
        cases[phase].append((key, g, negative, source, data))
    train = cases["train"]
    weights = weights_for([(d["rows"], g) for _, g, _, _, d in train])
    controls = sorted(
        (
            confidence(ranked(d["rows"], weights), weights)
            for _, _, neg, _, d in train
            if neg
        ),
        reverse=True,
    )
    threshold = controls[math.floor(0.02 * len(controls))]
    summary = {}
    examples = []
    for phase, samples in cases.items():
        counts = Counter()
        times = []
        for key, g, neg, base, data in samples:
            old = order(base["ranked"], "pairwise", old_weights)
            new = ranked(data["rows"], weights)
            original = list(dict.fromkeys(base["auto"] + base["review"]))
            old_extra = [r["issue"] for r in visible_candidates(original, old)]
            new_extra = [r["issue"] for r in visible_candidates(original, new)]
            old_ids = [r["issue"] for r in old]
            new_ids = [r["issue"] for r in new]
            before, after = (original + old_extra)[:5], (original + new_extra)[:5]
            auto = list(base["auto"])
            propose = bool(
                base["eligible"]
                and new
                and len(auto) < 5
                and confidence(new, weights) > threshold
            )
            if propose and new_ids[0] not in auto:
                auto.append(new_ids[0])
            counts.update(
                issues=1,
                positive=int(bool(g)),
                negative=int(neg),
                old_links=len(old_extra),
                new_links=len(new_extra),
                old_auto_negative=int(neg and bool(base["auto"])),
                new_auto_negative=int(neg and bool(auto)),
            )
            times.append(data["seconds"])
            if g:
                old_ok, new_ok = g in before, g in after
                counts.update(
                    old_pool=int(g in old_ids),
                    new_pool=int(g in new_ids),
                    old_top3=int(g in old_ids[:3]),
                    new_top3=int(g in new_ids[:3]),
                    old_visible=int(old_ok),
                    new_visible=int(new_ok),
                    gained=int(new_ok and not old_ok),
                    lost=int(old_ok and not new_ok),
                    missed_in_pool=int(not old_ok and g in old_ids),
                    missed_outside=int(not old_ok and g not in old_ids),
                    old_auto=int(g in base["auto"]),
                    new_auto=int(g in auto),
                    new_wrong_on_positive=int(
                        propose and new_ids[0] != g and new_ids[0] not in base["auto"]
                    ),
                )
                if phase != "train" and old_ok != new_ok:
                    examples.append(
                        {
                            "id": key,
                            "gold": g,
                            "phase": phase,
                            "before": before.index(g) + 1 if old_ok else None,
                            "after": after.index(g) + 1 if new_ok else None,
                        }
                    )
        summary[phase] = {
            **counts,
            "median_incremental_seconds": round(median(times), 4),
        }
    groups = [summary["main"], summary["confirmation"]]
    hist = summary["earlier_test"]
    manual = (
        all(
            s["new_visible"] >= s["old_visible"] and s["new_links"] <= s["old_links"]
            for s in groups
        )
        and sum(s["new_visible"] - s["old_visible"] for s in groups) >= 4
        and hist["new_top3"] >= 14
    )
    automatic = (
        all(
            s["new_auto"] > s["old_auto"]
            and (s["new_auto_negative"] - s["old_auto_negative"]) / s["negative"]
            <= 0.03
            for s in groups
        )
        and hist["new_auto"] >= 2
        and hist["new_auto_negative"] / hist["negative"] <= 0.03
    )
    return {
        "contract": tag,
        "groups": summary,
        "weights": weights,
        "threshold": round(threshold, 9),
        "adopt_manual": manual,
        "automatic_quality_pass": automatic,
        "paired_changes": examples,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["collect", "score", "verify"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    m = paths(a)
    if a.mode == "collect":
        collect(a, m)
    else:
        result = study(a, m)
        if not a.report:
            p.error("--report required")
        if a.mode == "score":
            write_json(a.report, result)
        elif result != load(a.report):
            raise ValueError("Duplicate history report differs.")
        for phase, s in result["groups"].items():
            print(
                phase,
                {
                    k: s[k]
                    for k in (
                        "old_top3",
                        "new_top3",
                        "old_visible",
                        "new_visible",
                        "old_auto",
                        "new_auto",
                        "old_auto_negative",
                        "new_auto_negative",
                        "new_pool",
                    )
                },
            )
        print("Decisions", result["adopt_manual"], result["automatic_quality_pass"])
