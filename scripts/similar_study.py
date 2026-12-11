"""Produce and verify as-of candidate rankings and score the two independent product decisions."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import mean, median
from time import monotonic

from candidate_dev_runs import panel
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_metrics import audit_evidence
from m8_reference import case_path
from m9_agent import delivery
from similar_rank import auto_score, calibrate, order, visible_candidates
from similar_reports import ReportIndex, rank_reports
from study_engine import ROOT, study_lock
from study_report import at_deadline
from symptom_panel import confirmation
from triage_candidates import eligible, verified_actions


def members(a):
    cfg, main, _ = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    _, more, later_gold, _ = confirmation(a.m1_dir, a.m2_dir, a.m8_dir)
    main_gold = {r["id"]: r for r in read_rows(a.m8_dir / "calibration-gold.jsonl")}
    historical = load(a.work_dir / "earlier-cases.json")
    if historical["sha256"] != sha256(canonical(historical["rows"])).hexdigest():
        raise ValueError("Historical case list differs from its receipt.")
    gold, inputs = {}, {}
    for name, rows, labels in (("main", main, main_gold), ("confirmation", more, later_gold)):
        for r in rows:
            k = r["id"]
            g = labels[k]
            inputs[k] = input_text(r)
            gold[k] = (name, g["as_of"], g["duplicate_gold"], g["negative"])
    parent = {}

    def find(k):
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def link(k, target):
        if target:
            parent[find(k)] = find(k.split("#")[0] + "#" + str(target))

    for k, (_, _, t, _) in gold.items():
        link(k, t)
    for r in historical["rows"]:
        link(r["id"], r["gold"])
    forbidden = {find(k) for k in gold}
    historical_test = {find(r["id"]) for r in historical["rows"] if r["as_of"] >= "2024"}
    skipped = Counter()
    for r in historical["rows"]:
        k = r["id"]
        name = "train" if r["as_of"] < "2024" else "earlier_test"
        if (
            find(k) in forbidden
            or name == "train"
            and (r["known_at"] >= "2024" or find(k) in historical_test)
        ):
            skipped[name] += 1
            continue
        gold[k] = (name, r["as_of"], r["gold"], not r["gold"])
    return cfg, inputs, gold, historical, dict(skipped)


def collect(a):
    cfg, inputs, gold, hist, _ = members(a)
    contract = {
        "method": checksum(ROOT / "docs/similar-reports-method.md"),
        "retrieval": checksum(ROOT / "scripts/similar_reports.py"),
        "history": hist["histories"],
        "earlier": hist["sha256"],
        "members": sha256(canonical(sorted(gold))).hexdigest(),
        "fresh": checksum(a.quality_dir / "fresh/run-contract.json"),
        "confirmation": checksum(a.quality_dir / "confirmation/run-contract.json"),
    }
    tag = study_lock(a.work_dir / "rankings", contract)
    encoder = Encoder(a.m2_dir / "bge")
    try:
        for repo in cfg["repositories"]["main"]:
            path = a.m2_dir / "histories" / (repo.replace("/", "_") + ".jsonl")
            if checksum(path) != hist["histories"][repo]:
                raise ValueError("Historical corpus changed.")
            raw_rows = read_rows(path)
            issue_index = IssueIndex(raw_rows, encoder)
            start = monotonic()
            index = ReportIndex(issue_index.rows)
            cold = monotonic() - start
            print(repo, "body index ready", round(cold, 2), "s", flush=True)
            timing = a.work_dir / "rankings" / (repo.replace("/", "_") + "-index.json")
            if not timing.exists():
                write_json(timing, {"seconds": cold, "rows": len(raw_rows)})
            total = 0
            for k, (phase, when, _, _) in sorted(gold.items()):
                owner, num = k.split("#")
                if owner != repo:
                    continue
                n = int(num)
                dest = case_path(a.work_dir / "rankings", phase, k)
                if dest.exists():
                    continue
                rawrow = index.rows[n]
                if rawrow["created"] != when:
                    raise ValueError("Issue timestamp changed.")
                actions = []
                auto, review = [], []
                clean = True
                prefix_sha = None
                if phase in ("main", "confirmation"):
                    parent = a.quality_dir / ("fresh" if phase == "main" else "confirmation")
                    source = case_path(parent, "Agent", k)
                    raw = at_deadline(load(source), cfg["runner"]["wall_seconds"])
                    prefix_sha = checksum(source)
                    audit_evidence(parent, raw, k, when)
                    actions = verified_actions(raw, parent / "replay", repo, when)
                    result = delivery(raw, parent / "replay", {"repo": repo, "issue": n, "created": when})
                    auto = [d["issue"] for d in result["answer"]["duplicates"]]
                    review = [result["review_issue"]["issue"]] if result["review_issue"] else []
                    clean = eligible(raw)
                    initial = inputs[k]
                else:
                    if rawrow["body_since"] != when:
                        raise ValueError("Earlier initial report was edited.")
                    initial = input_text({"title": rawrow["titles"][0][1], "body": rawrow["body"]})
                clock = monotonic()
                ranked = rank_reports(index, issue_index, repo, n, when, initial, actions, clock + 30)
                elapsed = monotonic() - clock
                for r in ranked:
                    if r["issue"] == n or r["ref"] != f"issue#{r['issue']}" or r["created_at"] >= when:
                        raise ValueError("Ranked issue outside as-of boundaries.")
                seen = sorted(
                    {
                        hit["issue"]
                        for kind, data in actions
                        if kind in ("search_issues", "read_issue")
                        for hit in data.get("hits", [data])
                    }
                )
                write_json(
                    dest,
                    {
                        "id": k,
                        "contract": tag,
                        "as_of": when,
                        "prefix": prefix_sha,
                        "ranked": ranked,
                        "auto": auto,
                        "review": review,
                        "eligible": clean,
                        "seen": seen,
                        "seconds": elapsed,
                    },
                )
                total += 1
                if total % 100 == 0:
                    print(repo, total, "new cases", flush=True)
    finally:
        encoder.close()


def measure(rows, model):
    p = [r for r in rows if r["gold"]]
    n = [r for r in rows if r["negative"]]
    result = {"issues": len(rows), "positive": len(p), "negative": len(n)}
    for method in ("title", "fusion", "pairwise"):
        counts = [0] * 3
        for r in p:
            ids = [v["issue"] for v in order(r["ranked"], method, model["weights"])]
            for i, count in enumerate((1, 3, 5)):
                counts[i] += r["gold"] in ids[:count]
        result[method] = dict(zip(("top1", "top3", "top5"), counts, strict=True))

    def compute(r, method):
        ranked = order(r["ranked"], method, model["weights"])
        old = r["auto"] + r["review"]
        added = [v["issue"] for v in visible_candidates(old, ranked)]
        autos = list(r["auto"])
        if (
            r["eligible"]
            and model["train_auto_enabled"]
            and ranked
            and len(autos) < 5
            and auto_score(ranked) > model["threshold"]
            and ranked[0]["issue"] not in autos
        ):
            autos.append(ranked[0]["issue"])
        return old, added, autos

    active = model["method"]
    for method in {"title", active}:
        values = [(r, *compute(r, method)) for r in rows]
        result["delivery_" + method] = {
            "visible_old": sum(r["gold"] in old[:5] for r, old, added, auto in values if r["gold"]),
            "visible_expanded": sum(
                r["gold"] in (old + added)[:5] for r, old, added, auto in values if r["gold"]
            ),
            "extra_links": sum(len(added) for _, _, added, _ in values),
            "extra_links_on_negatives": sum(len(added) for r, _, added, _ in values if r["negative"]),
            "negatives_with_extra_links": sum(bool(added) for r, _, added, _ in values if r["negative"]),
            "old_auto_hits": sum(r["gold"] in r["auto"] for r, _, _, _ in values if r["gold"]),
            "new_auto_hits": sum(r["gold"] in auto[:5] for r, _, _, auto in values if r["gold"]),
            "old_auto_negative": sum(bool(r["auto"]) for r, _, _, _ in values if r["negative"]),
            "new_auto_negative": sum(bool(auto) for r, _, _, auto in values if r["negative"]),
            "extra_wrong_targets_on_positives": sum(
                any(v not in r["auto"] and v != r["gold"] for v in auto)
                for r, _, _, auto in values
                if r["gold"]
            ),
        }
    result["gold_seen_by_agent"] = sum(r["gold"] in r["seen"] for r in p)
    result["gold_in_pool"] = sum(any(v["issue"] == r["gold"] for v in r["ranked"]) for r in p)
    result["gold_in_historical_index"] = sum(r["target_visible"] for r in p)
    result["gold_body_visible"] = sum(r["target_body_visible"] for r in p)
    pairs = Counter()
    for r in p:
        a = r["gold"] in [v["issue"] for v in order(r["ranked"], "title", model["weights"])[:3]]
        b = r["gold"] in [v["issue"] for v in order(r["ranked"], active, model["weights"])[:3]]
        pairs["both" if a and b else "title_only" if a else "selected_only" if b else "neither"] += 1
    result["equal_top3_pairs"] = dict(pairs)
    result["mean_seconds"] = round(mean(r["seconds"] for r in rows), 4)
    result["median_seconds"] = round(median(r["seconds"] for r in rows), 4)
    return result


def score(a):
    cfg, _, gold, hist, skipped = members(a)
    folder = a.work_dir / "rankings"
    lock = load(folder / "run-contract.json")
    contract = lock["contract"]
    if (
        sha256(canonical(contract)).hexdigest() != lock["hash"]
        or contract["retrieval"] != checksum(ROOT / "scripts/similar_reports.py")
        or contract["method"] != checksum(ROOT / "docs/similar-reports-method.md")
        or contract["history"] != hist["histories"]
        or any(
            contract[name] != checksum(a.quality_dir / name / "run-contract.json")
            for name in ("fresh", "confirmation")
        )
        or contract["members"] != sha256(canonical(sorted(gold))).hexdigest()
        or contract["earlier"] != hist["sha256"]
    ):
        raise ValueError("Frozen retrieval or membership changed.")
    groups = {p: [] for p in ("train", "earlier_test", "main", "confirmation")}
    clocks = {}
    for repo, expected in hist["histories"].items():
        source = a.m2_dir / "histories" / (repo.replace("/", "_") + ".jsonl")
        if checksum(source) != expected:
            raise ValueError("Historical source differs from the retrieval corpus.")
        clocks[repo] = {
            v["number"]: (v["created"], v["body_since"], v["titles"][0][0])
            for v in read_rows(source)
            if v["titles"]
        }
    hashes = {}
    for k, (phase, when, target, negative) in gold.items():
        path = case_path(folder, phase, k)
        r = load(path)
        if r["id"] != k or r["contract"] != lock["hash"] or r["as_of"] != when:
            raise ValueError("Invalid ranking identity.")
        if phase in ("main", "confirmation"):
            parent = a.quality_dir / ("fresh" if phase == "main" else "confirmation")
            if r["prefix"] != checksum(case_path(parent, "Agent", k)):
                raise ValueError("Shared Agent prefix changed.")
        hashes[k] = checksum(path)
        clock = clocks[k.split("#")[0]].get(target)
        visible = bool(clock and max(clock[0], clock[2]) < when)
        groups[phase].append(
            {
                **r,
                "gold": target,
                "negative": negative,
                "target_visible": visible,
                "target_body_visible": bool(visible and clock[1] < when),
            }
        )
    model = calibrate([(r["ranked"], r["gold"]) for r in groups["train"]])
    results = {phase: measure(rows, model) for phase, rows in groups.items()}
    method = model["method"]

    def decision(phase):
        return results[phase]["delivery_" + method]

    historical = results["earlier_test"]
    auto = (
        model["train_auto_enabled"]
        and decision("earlier_test")["new_auto_hits"] > 0
        and decision("earlier_test")["new_auto_negative"] <= 0.03 * historical["negative"]
        and all(
            decision(p)["new_auto_hits"] > decision(p)["old_auto_hits"]
            and decision(p)["new_auto_negative"] - decision(p)["old_auto_negative"]
            <= 0.03 * results[p]["negative"]
            for p in ("main", "confirmation")
        )
    )

    def improved(p, m):
        d = results[p]["delivery_" + m]
        return d["visible_expanded"] > d["visible_old"]

    chosen = (
        method
        if historical[method]["top3"] >= historical["title"]["top3"]
        and all(improved(p, method) for p in ("main", "confirmation"))
        else None
    )
    if not chosen and all(improved(p, "title") for p in ("main", "confirmation")):
        chosen = "title"
    gold_evidence = {r["id"]: r["evidence"] for r in hist["rows"]}
    historical_audit = []
    for r in sorted(groups["earlier_test"], key=lambda row: row["id"]):
        if not r["gold"]:
            continue
        case = {"issue": r["id"], "target": r["gold"], "github_evidence_id": gold_evidence[r["id"]]}
        for field, ranker in (("title_rank", "title"), ("selected_rank", method)):
            ids = [v["issue"] for v in order(r["ranked"], ranker, model["weights"])]
            case[field] = ids.index(r["gold"]) + 1 if r["gold"] in ids else None
        historical_audit.append(case)
    return {
        "model": model,
        "groups": results,
        "purged": skipped,
        "historical_sha256": hist["sha256"],
        "frozen_histories": hist["histories"],
        "historical_positive_audit": historical_audit,
        "contract": lock["hash"],
        "rankings_sha256": sha256(canonical(hashes)).hexdigest(),
        "cold_index_seconds": {
            repo: load(folder / (repo.replace("/", "_") + "-index.json"))["seconds"]
            for repo in cfg["repositories"]["main"]
        },
        "automatic": bool(auto),
        "on_demand": chosen,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("collect", "score", "verify"))
    for n in ("m1", "m2", "m8", "work", "quality"):
        parser.add_argument("--" + n + "-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.work_dir.resolve().is_relative_to(ROOT) and not args.work_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        parser.error("Use a private directory for case evidence.")
    if args.mode == "collect":
        collect(args)
    else:
        computed = score(args)
        if not args.report:
            parser.error("A report path is required.")
        if args.mode == "score":
            write_json(args.report, computed)
        elif canonical(computed) != canonical(load(args.report)):
            raise ValueError("Published results differ from verified outputs.")
        for cohort, g in computed["groups"].items():
            print(cohort, g)
        print(
            "fit", computed["model"], "automatic", computed["automatic"], "on demand", computed["on_demand"]
        )
