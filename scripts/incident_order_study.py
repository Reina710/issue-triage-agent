"""Audit the manual comparison order and export development-only preview receipts."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path

from history_routes import ranked
from incident_order import rerank
from incident_preview import fingerprint, preview_ranking
from incident_run import DEV, EVALUATION
from incident_study import PANELS, POLICY, billing, digest, evaluation_digest, verified
from m1_github import write_json
from m1_probe import load
from m3_pilot import checksum
from m8_reference import case_path
from m9_similar import public_rows
from similar_rank import visible_candidates
from study_engine import ROOT

REPORT = ROOT / "docs/incident-order-results.json"


def rank(rows, target):
    return next((i for i, row in enumerate(rows, 1) if row["issue"] == target), None)


def visible(original, rows):
    return (original + [r["issue"] for r in visible_candidates(original, rows)])[:5]


def replay_dashboard(data, cases, votes, expected):
    weights = load(ROOT / "configs/history-ranking.json")["weights"]
    for r in cases:
        key, phase = r["id"], r["phase"]
        if phase not in PANELS:
            continue
        source = case_path(data / "similar-reports/rankings", phase, key)
        base = load(source)
        candidates = load(case_path(data / "retrieval-depth/duplicates", phase, key))
        if candidates["baseline"] != checksum(source):
            raise ValueError("History receipt does not match the ranking.")
        original = {v["issue"]: v for v in base["ranked"]}
        # Archived reranking features omit the titles. Recover them from the verified as-of views.
        ordered = [
            {
                "title_rank": None,
                **r["visible_issues"][v["issue"]],
                **original.get(v["issue"], {}),
                **v,
            }
            for v in ranked(candidates["rows"], weights)[:5]
        ]
        repo, n = key.split("#")
        job = {**r["initial"], "repo": repo, "issue": int(n), "created": r["when"]}
        result = {
            "source": "historical_rehearsal",
            "answer": {"duplicates": [{"issue": i} for i in base["auto"]]},
            "review_issue": {"issue": base["review"][0]} if base["review"] else None,
        }
        pinned = list(dict.fromkeys(base["auto"] + base["review"]))
        preview = preview_ranking(job, result, ordered, votes)
        for name, rows in (("before_visible", ordered), ("after_visible", preview)):
            delivered = public_rows(job, result, rows)
            if pinned + [item["issue"] for item in delivered] != expected[key][name]:
                raise ValueError(
                    "Dashboard presentation differs from the measured ranking."
                )


def tally(rows):
    counts = Counter(issues=len(rows), positive=0, reordered=0, controls_reordered=0)
    for limit in (1, 3, 5):
        counts.update(
            {f"{k}_top{limit}": 0 for k in ("before", "after", "gained", "lost")}
        )
    for r in rows:
        counts["reordered"] += r["moved"]
        counts["controls_reordered"] += int(r["negative"] and r["moved"])
        if "before_visible" in r:
            for prefix in ("before", "after"):
                shown = r[prefix + "_visible"]
                counts[prefix + "_links"] += len(shown)
                counts[prefix + "_visible_hits"] += int(r["gold"] in shown)
                counts[prefix + "_first_visible"] += int(r["gold"] in shown[:1])
        if not r["gold"]:
            continue
        counts["positive"] += 1
        for limit in (1, 3, 5):
            before = (r["before"] or 6) <= limit
            after = (r["after"] or 6) <= limit
            counts[f"before_top{limit}"] += before
            counts[f"after_top{limit}"] += after
            counts[f"gained_top{limit}"] += after and not before
            counts[f"lost_top{limit}"] += before and not after
    return dict(counts)


def evaluate_order(data):
    cases = verified(data, EVALUATION)
    if (
        evaluation_digest({r["id"]: r for r in cases})
        != load(POLICY)["evaluation_inputs"]
    ):
        raise ValueError("Original evaluation inputs changed.")
    check = verified(data, {"order_check"})
    seen = set()
    for r in cases + verified(data, {"train"}):
        seen.add(r["id"])
        if r["gold"]:
            seen.add(r["id"].split("#")[0] + "#" + str(r["gold"]))
    for r in check:
        family = {r["id"], r["id"].split("#")[0] + "#" + str(r["gold"])}
        if seen & family or not r["gold"] or not r["receipt"]:
            raise ValueError(
                "The ordering check must have disjoint, evidenced targets."
            )
        seen.update(family)
    groups = defaultdict(list)
    votes = {}
    for r in [*cases, *check]:
        key, phase, gold = r["id"], r["phase"], r["gold"]
        before = r["pairs"]
        after = rerank(before, r["a"])
        if sorted(p["issue"] for p in before) != sorted(p["issue"] for p in after):
            raise ValueError("Ordering must preserve candidate membership.")
        item = {
            "id": key,
            "gold": gold,
            "negative": r["negative"],
            "before": rank(before, gold),
            "after": rank(after, gold),
            "moved": before != after,
        }
        if phase in PANELS:
            base = load(case_path(data / "similar-reports/rankings", phase, key))
            original = list(dict.fromkeys(base["auto"] + base["review"]))
            item.update(
                before_visible=visible(original, before),
                after_visible=visible(original, after),
            )
            if len(item["before_visible"]) != len(item["after_visible"]):
                raise ValueError("Manual slot count changed.")
        if phase in DEV and before != after:
            votes[key] = {
                "input": fingerprint(key, r["when"], r["initial"], before),
                "vote": {
                    name: r["a"][name]
                    for name in (
                        "issue",
                        "rank",
                        "valid",
                        "grade",
                        "conflict",
                        "new_quote",
                        "old_quote",
                    )
                },
            }
        if phase == "order_check":
            item.update(
                evidence=r["receipt"],
                before_ids=[p["issue"] for p in before],
                after_ids=[p["issue"] for p in after],
            )
        groups[phase].append(item)
    expected = {r["id"]: r for p in PANELS for r in groups[p]}
    replay_dashboard(data, cases, votes, expected)
    reports = {name: tally(rows) for name, rows in groups.items()}
    reports["panels"] = tally(groups["main"] + groups["confirmation"])
    result = reports["order_check"]
    passed = (
        result["positive"] >= 20
        and result["after_top1"] - result["before_top1"] >= 3
        and result["after_top3"] >= result["before_top3"]
    )
    examples = groups["order_check"]
    return {
        "groups": reports,
        "check_by_repo": {
            repo: tally([r for r in examples if r["id"].startswith(repo + "#")])
            for repo in sorted({r["id"].split("#")[0] for r in examples})
        },
        "check_examples": examples,
        "check_billing": billing(check),
        "preview_eligible": passed,
        "preview_sha256": digest(votes),
        "manual_changes": [
            r
            for p in sorted(PANELS)
            for r in groups[p]
            if r["gold"] and r["before_visible"] != r["after_visible"]
        ],
    }, votes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["score", "verify"])
    parser.add_argument("--data", required=True, type=Path)
    args = parser.parse_args()
    report, votes = evaluate_order(args.data)
    preview = args.data / "incident-judge/manual-preview.json"
    if args.mode == "score":
        if report["preview_eligible"]:
            write_json(preview, votes)
        write_json(REPORT, report)
    elif load(REPORT) != report or (
        report["preview_eligible"] and load(preview) != votes
    ):
        raise ValueError("Manual ranking comparison differs.")
    print(report["groups"]["order_check"], "preview", report["preview_eligible"])
