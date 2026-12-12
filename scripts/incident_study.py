"""Calibrate on earlier reports and replay the blinded judge from the charge ledger."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import median

from duplicate_decision import propose
from duplicate_symptoms import accepted_answer
from incident_inputs import evaluation_digest, histories, samples
from incident_judge import calibrate, decide
from incident_run import (
    COMPARISONS,
    EVALUATION,
    case_input,
    compare,
    comparison_tag,
    contract,
    run_name,
)
from incident_support import corroborated, review_candidate
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_agent import evidence_from
from m3_pilot import checksum
from m8_reference import case_path
from pilot_billing import measured_cny
from study_engine import ROOT
from study_report import at_deadline
from triage_candidates import eligible, verified_actions

POLICY = ROOT / "configs/incident-judge-calibration.json"
REPORT = ROOT / "docs/incident-judge-results.json"


def digest(value):
    return sha256(canonical(value)).hexdigest()


def receipts(db, run, model):
    responses = {}
    fees = Decimal(0)
    unknown = Decimal(0)
    for turn, stamp, state, result, usage, ceiling in db.execute(
        "SELECT turn,payload_sha,state,result_json,usage_json,cny_ceiling FROM agent_calls WHERE run=?",
        (run,),
    ):
        if state != "done":
            raise ValueError("Unsettled comparison request.")
        answer, usage = json.loads(result), json.loads(usage)
        fee = measured_cny(usage, model)
        if fee > Decimal(str(ceiling)) + Decimal("1e-12") or any(
            usage[k] != answer[k] for k in ("prompt_tokens", "completion_tokens")
        ):
            raise ValueError("Comparison usage differs from its reservation.")
        responses[turn] = (stamp, answer)
        fees += fee
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='transport_costs'"
    ).fetchone():
        for turn, stamp, ceiling in db.execute(
            "SELECT turn,payload_sha,cny_ceiling FROM transport_costs WHERE run=?",
            (run,),
        ):
            if turn in responses:
                raise ValueError("Repeated request after a missing response.")
            responses[turn] = (stamp, None)
            unknown += Decimal(str(ceiling))
    return responses, fees, unknown


def replay(cfg, db, tag, case, history, saved):
    key = case["id"]
    new, olds, stamp = case_input(case, history)
    responses, fees, unknown = receipts(db, run_name(tag, key), cfg["model"])

    def ask(stage, payload):
        fingerprint, answer = responses.pop(stage)
        if fingerprint != digest(payload):
            raise ValueError(
                "Submitted prompt differs from the expected blinded packet."
            )
        return answer

    checked = compare(
        cfg, key, new, olds, ask, first_only=case["phase"] == "order_check"
    )
    for current, stored in zip(checked["turns"], saved["turns"], strict=True):
        if current["unavailable"]:
            # Missing responses are abstentions. Only the live run measured wait time.
            current["elapsed"] = stored["elapsed"]
    if responses or saved != {"id": key, "tag": tag, "inputs": stamp, **checked}:
        raise ValueError("The model ledger and stored verdict differ.")
    return {
        **case,
        **checked,
        "visible_issues": {
            n: {
                "issue": n,
                "ref": f"issue#{n}",
                "title": doc["title"],
                "created_at": history[n]["created"],
            }
            for n, doc in olds.items()
        },
        "fees": fees,
        "unknown_fees": unknown,
        "digest": digest(saved),
    }


def verified(data, phases):
    cfg = load(ROOT / "configs/experiment.json")
    cases = samples(data, phases)
    tag = comparison_tag(data, phases, cases)
    rows = []
    with closing(
        sqlite3.connect(
            f"file:{data.as_posix()}/m1/model-ledger.sqlite?mode=ro", uri=True
        )
    ) as db:
        for repo, history in histories(data):
            for key, case in sorted(cases.items()):
                if key.startswith(repo + "#"):
                    path = case_path(data / COMPARISONS, case["phase"], key)
                    rows.append(replay(cfg, db, tag, case, history, load(path)))
    if len(cases) != len(rows) or {r["phase"] for r in rows} != phases:
        raise ValueError("Missing comparison group.")
    return rows


def billing(rows):
    turns = [turn for row in rows for turn in row["turns"]]
    missing = sum(t["unavailable"] for t in turns)
    return {
        "confirmed": len(turns) - missing,
        "unconfirmed": missing,
        "confirmed_cny": round(float(sum(r["fees"] for r in rows)), 9),
        "unconfirmed_cny_ceiling": round(
            float(sum(r["unknown_fees"] for r in rows)), 9
        ),
        "median_judging_seconds": round(
            median(sum(t["elapsed"] for t in r["turns"]) for r in rows), 3
        ),
    }


def input_hash(rows):
    return digest([(r["id"], r["gold"], r["negative"], r["digest"]) for r in rows])


def fit(data):
    rows = verified(data, {"train"})
    review = [review_candidate(r["a"], r["b"]) for r in rows]
    support = [corroborated(r["a"], r["b"], r["pairs"]) for r in rows]
    return {
        **calibrate(rows),
        "contract": contract(data),
        "controls_code": checksum(ROOT / "scripts/incident_support.py"),
        "controls_method": checksum(ROOT / "docs/incident-judge-controls.md"),
        "review": measure(rows, [[n] if n else [] for n in review]),
        "corroborated": measure(rows, [[n] if n else [] for n in support]),
        "training_digest": input_hash(rows),
        "evaluation_inputs": evaluation_digest(samples(data, EVALUATION)),
        "issues": len(rows),
        "positive": sum(bool(r["gold"]) for r in rows),
        "negative": sum(r["negative"] for r in rows),
        "valid_first": sum(r["a"]["valid"] for r in rows),
        "second_calls": sum(len(r["turns"]) == 2 for r in rows),
        "billing": billing(rows),
    }


def measure(rows, predictions):
    counts = Counter(
        hits=0, negative_flags=0, wrong_target=0, unscored_flags=0, flagged=0
    )
    for row, targets in zip(rows, predictions, strict=True):
        if not targets:
            continue
        counts["flagged"] += 1
        if row["gold"]:
            counts["hits" if row["gold"] in targets else "wrong_target"] += 1
        elif row["negative"]:
            counts["negative_flags"] += 1
        else:
            counts["unscored_flags"] += 1
    return dict(counts)


PANELS = {"main", "confirmation"}
VARIANTS = ("local", "one_pass", "two_pass", "review", "corroborated")


def budget_reason(raw, turns, overhead, limits):
    if not eligible(raw):
        return "invalid_finish"
    if len(raw["trace"]) + len(turns) > limits["max_steps"]:
        return "steps"
    remaining = limits["token_budget"] - raw["tokens"]
    for turn in turns:
        if turn["reserve"] > remaining:
            return "tokens"
        remaining -= turn["tokens"]
    elapsed = raw["elapsed_seconds"] + overhead + sum(t["elapsed"] for t in turns)
    if elapsed > limits["wall_seconds"] - 0.25:
        return "deadline"
    return "fits"


def projected(data, row, limits):
    """Replay after the existing answer, charging the measured retrieval and file stages."""
    key, phase = row["id"], row["phase"]
    if row["auto"]:
        return "already_flagged"
    if not row["eligible"]:
        return "invalid_finish"
    base = data / "candidate-quality"
    main = phase == "main"
    agent = base / ("fresh" if main else "confirmation")
    source = case_path(agent, "Agent", key)
    raw = at_deadline(load(source), limits["wall_seconds"])
    file_stage = base / ("comparisons/fresh-files" if main else "symptoms-confirmation")
    files = load(case_path(file_stage, "cases", key))
    protected = load(case_path(data / "retrieval-depth/protected", phase, key))
    retrieval = load(case_path(data / "similar-reports/rankings", phase, key))
    ranking = load(case_path(data / "retrieval-depth/duplicates", phase, key))
    if not (
        files["baseline_sha256"]
        == protected["prefix"]
        == retrieval["prefix"]
        == checksum(source)
    ):
        raise ValueError("Mismatched parent Agent receipt.")
    if retrieval["auto"] != row["auto"] or raw["answer"]["duplicates"]:
        raise ValueError("Stored automatic targets differ.")
    ops = files["searches"] if main else files["file_searches"]
    file_cost = files["extra_seconds"] if main else sum(v["seconds"] for v in ops)
    overhead = (
        file_cost
        + protected["extra_seconds"]
        + retrieval["seconds"]
        + ranking["seconds"]
    )
    outcome = budget_reason(raw, row["turns"], overhead, limits)
    target = row["two_pass"] or row["review"]
    if outcome != "fits" or target is None:
        return outcome
    # Both two-pass variants can only choose one common, verified earlier issue.
    repo = key.split("#")[0]
    when = row["when"]
    actions = verified_actions(raw, agent / "replay", repo, when)
    refs = {
        ref: owner
        for _, entry in actions
        for ref, owner in evidence_from({"ok": True, "data": entry}).items()
    }
    if target not in row["turns"][0]["order"] or target not in row["turns"][1]["order"]:
        raise ValueError("Proposed target was not supplied to both comparisons.")
    refs.update(evidence_from({"ok": True, "data": row["visible_issues"][target]}))
    answer = accepted_answer(raw, {"reason": "same", "issue": target}, refs, when, repo)
    if [v["issue"] for v in answer["duplicates"]] != [target]:
        raise ValueError("Proposed target failed final validation.")
    return outcome


def targets(n):
    return [n] if n else []


def group_report(rows):
    standalone = {
        variant: measure(rows, [targets(r[variant]) for r in rows])
        for variant in VARIANTS
    }
    result = {
        "issues": len(rows),
        "positive": sum(bool(r["gold"]) for r in rows),
        "negative": sum(r["negative"] for r in rows),
        "retrieved_top5": sum(r["gold_rank"] is not None for r in rows),
        "retrieved_top1": sum(r["gold_rank"] == 1 for r in rows),
        "first_nominated_correctly": sum(
            bool(r["gold"]) and r["a"]["issue"] == r["gold"] for r in rows
        ),
        "both_nominated_correctly": sum(
            bool(r["gold"]) and r["a"]["issue"] == r["b"]["issue"] == r["gold"]
            for r in rows
        ),
        "valid_first": sum(r["a"]["valid"] for r in rows),
        "second_calls": sum(len(r["turns"]) == 2 for r in rows),
        "standalone": standalone,
        "billing": billing(rows),
        "sample_digest": input_hash(rows),
    }
    if rows[0]["phase"] in PANELS | {"remaining"}:
        result["baseline"] = measure(rows, [r["auto"] for r in rows])
        result["previous_local_overlay"] = measure(
            rows,
            [r["auto"] or (targets(r["local"]) if r["eligible"] else []) for r in rows],
        )
    if rows[0]["phase"] in PANELS:
        result["budget"] = dict(Counter(r["budget"] for r in rows))
        result["budgeted"] = {
            variant: measure(
                rows,
                [
                    r["auto"] or (targets(r[variant]) if r["budget"] == "fits" else [])
                    for r in rows
                ],
            )
            for variant in ("two_pass", "review", "corroborated")
        }
        result["blocked_hits"] = {
            variant: dict(
                Counter(
                    r["budget"]
                    for r in rows
                    if r["gold"]
                    and r[variant] == r["gold"]
                    and r["gold"] not in r["auto"]
                    and r["budget"] != "fits"
                )
            )
            for variant in result["budgeted"]
        }
    return result


def gates(groups, variant):
    panels = [groups[k] for k in sorted(PANELS)]
    gains = [p["budgeted"][variant]["hits"] - p["baseline"]["hits"] for p in panels]
    result = {
        "each_panel_improves": min(gains) > 0,
        "five_more_in_budget": sum(gains) >= 5,
        "both_control_increases_at_most_3pp": all(
            100
            * (
                p["budgeted"][variant]["negative_flags"]
                - p["baseline"]["negative_flags"]
            )
            <= 3 * p["negative"]
            for p in panels
        ),
    }
    for phase, minimum in (("earlier_test", 3), ("new_audit", 5), ("fresh", 3)):
        g = groups[phase]
        metrics = g["standalone"][variant]
        result[phase + "_hits"] = metrics["hits"] >= minimum
        result[phase + "_controls"] = (
            100 * metrics["negative_flags"] <= 3 * g["negative"]
        )
    fresh = groups["fresh"]
    result["fresh_sample_size"] = fresh["positive"] >= 20 and fresh["negative"] >= 60
    result["fresh_hits"] &= (
        10 * fresh["standalone"][variant]["hits"] >= fresh["positive"]
    )
    return result


def evaluate(data, frozen):
    cfg = load(ROOT / "configs/experiment.json")
    old = load(ROOT / "configs/automatic-duplicate-calibration.json")
    rows = verified(data, EVALUATION)
    groups = defaultdict(list)
    details = []
    for r in rows:
        a, b, pairs = r["a"], r["b"], r["pairs"]
        r.update(
            gold_rank=next(
                (i for i, p in enumerate(pairs, 1) if p["issue"] == r["gold"]), None
            ),
            local=propose(pairs, old, True, []),
            one_pass=decide(a, a, frozen["rule"]),
            two_pass=decide(a, b, frozen["rule"]),
            review=review_candidate(a, b),
            corroborated=corroborated(a, b, pairs),
        )
        if r["phase"] in PANELS:
            r["budget"] = projected(data, r, cfg["runner"])
        groups[r["phase"]].append(r)
        if r["gold"] or any(r[k] for k in VARIANTS):
            details.append(
                {
                    "id": r["id"],
                    "phase": r["phase"],
                    "gold": r["gold"],
                    "negative": r["negative"],
                    "gold_rank": r["gold_rank"],
                    "nominated": a["issue"],
                    "challenged": b["issue"],
                    **{name: r[name] for name in VARIANTS},
                    **(
                        {"evidence": r["receipt"]}
                        if r["phase"] == "fresh" and r["gold"]
                        else {}
                    ),
                    **(
                        {"budget": r["budget"], "existing": r["auto"]}
                        if r["phase"] in PANELS
                        else {}
                    ),
                }
            )
    reports = {phase: group_report(group) for phase, group in groups.items()}
    reports["panels"] = group_report(groups["main"] + groups["confirmation"])
    by_repo = {
        owner: group_report(
            [r for r in groups["fresh"] if r["id"].startswith(owner + "#")]
        )
        for owner in cfg["repositories"]["main"]
    }
    checks = {
        name: gates(reports, name) for name in ("two_pass", "review", "corroborated")
    }
    return {
        "model": cfg["model"]["api_model"],
        "policy_sha256": digest(frozen),
        "previous_policy_sha256": digest(old),
        "evaluation_cases": len(rows),
        "evaluation_billing": billing(rows),
        "groups": reports,
        "fresh_by_repo": by_repo,
        "fresh_sampling": load(data / "incident-judge/fresh.json")["stats"],
        "gates": checks,
        "adopt": all(checks["two_pass"].values()),
        "positives_and_proposals": details,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["fit", "score", "verify"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--policy", type=Path, default=POLICY)
    p.add_argument("--report", type=Path, default=REPORT)
    args = p.parse_args()
    frozen = fit(args.data)
    if args.mode == "fit":
        if args.policy.exists() and load(args.policy) != frozen:
            raise ValueError("Existing calibration differs.")
        write_json(args.policy, frozen)
        print(frozen)
        return
    if frozen != load(args.policy):
        raise ValueError("Calibration does not reproduce.")
    result = evaluate(args.data, frozen)
    if args.mode == "score":
        write_json(args.report, result)
    elif load(args.report) != result:
        raise ValueError("Published comparison differs.")
    print(result["gates"])


if __name__ == "__main__":
    main()
