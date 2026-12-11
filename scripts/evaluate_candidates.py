"""Paired development comparison of the hardened Agent with and without local evidence selection."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import mean
from time import monotonic

from candidate_dev_runs import panel
from dev_metrics import interval
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository, Tools, canonical
from m3_agent import FINISH_VALIDATOR, Replay, evidence_from
from m3_pilot import checksum
from m8_data import read_rows
from m8_metrics import audit_evidence, label_scores
from m8_protocol import reference_digest
from m8_reference import case_path
from m9_verify import ro
from pilot_billing import unconfirmed
from study_engine import ROOT, study_lock
from study_report import at_deadline, bill
from triage_candidates import enhance, verified_actions, verified_object


def summarize(records):
    metrics = {}
    for side in ("before", "after"):
        files, first, duplicates, negatives, reciprocal, path_matches = [], [], [], [], [], []
        labels, predictions, all_files, wall = [], [], [], []
        for r in records:
            a, g = r[side], r["gold"]
            paths = [f["path"] for f in a["files"][:5]]
            candidates = [v["issue"] for v in a["duplicates"][:5]]
            all_files.append(len(paths))
            if g["files_gold"]:
                matches = [p in g["files_gold"] for p in paths]
                path_matches.extend(matches)
                files.append(any(matches))
                first.append(bool(matches and matches[0]))
            target = g["duplicate_gold"]
            if target:
                duplicates.append(target in candidates)
                reciprocal.append(1 / (1 + candidates.index(target)) if target in candidates else 0)
            if g["negative"]:
                negatives.append(bool(candidates))
            labels.append(g["gold"])
            predictions.append(a["label"])
            if r["base_seconds"] is not None:
                wall.append(r["base_seconds"] + (r["extra_seconds"] if side == "after" else 0))
        label = label_scores(labels, predictions, load(ROOT / "configs/cascade.json")["labels"], 20)
        metrics[side] = {
            "files_at_5": [sum(files), len(files)],
            "files_at_1": [sum(first), len(first)],
            "correct_returned_paths_on_file_gold": [sum(path_matches), len(path_matches)],
            "all_returned_paths": sum(all_files),
            "duplicate_at_5": [sum(duplicates), len(duplicates)],
            "mrr_at_5": round(mean(reciprocal), 5),
            "negative_flagged": [sum(negatives), len(negatives)],
            "labels": [label["correct"], label["n"]],
            "macro_f1": round(label["macro_f1"], 6),
            "mean_seconds": round(mean(wall), 4),
            "timed_n": len(wall),
        }
    paired = {}
    for task in ("files", "duplicate", "negative"):
        pairs = []
        for r in records:
            g = r["gold"]
            if task == "files" and g["files_gold"]:
                pairs.append(
                    tuple(any(x["path"] in g["files_gold"] for x in r[k]["files"][:5]) for k in metrics)
                )
            elif task == "duplicate" and g["duplicate_gold"]:
                pairs.append(
                    tuple(
                        any(x["issue"] == g["duplicate_gold"] for x in r[k]["duplicates"][:5])
                        for k in metrics
                    )
                )
            elif task == "negative" and g["negative"]:
                pairs.append(tuple(bool(r[k]["duplicates"]) for k in metrics))
        c = Counter(pairs)
        paired[task] = {
            "both": c[True, True],
            "old_only": c[True, False],
            "new_only": c[False, True],
            "neither": c[False, False],
            "delta_95": interval([int(b) - int(a) for a, b in pairs], "candidate-dev-paired-v1/" + task),
        }
    new, old = metrics["after"], metrics["before"]
    ddup = new["duplicate_at_5"][0] - old["duplicate_at_5"][0]
    dneg = new["negative_flagged"][0] - old["negative_flagged"][0]
    total_fee = sum(r["fee"] for r in records)
    changed = Counter(s["name"] for r in records for s in r["searches"])
    return {
        "issues": len(records),
        "metrics": metrics,
        "paired": paired,
        "proposed_default": {
            "files": new["files_at_5"][0] > old["files_at_5"][0]
            and new["files_at_1"][0] >= old["files_at_1"][0],
            "duplicates": (ddup > 0 and dneg <= old["negative_flagged"][1] * 0.03)
            or (ddup >= 0 and dneg < 0),
        },
        "model_calls_shared": sum(r["calls"] for r in records),
        "confirmed_before_coupon_cny": round(total_fee, 8),
        "per_issue_cny": round(total_fee / len(records), 9),
        "unconfirmed_attempts": sum(r["unconfirmed"][0] for r in records),
        "unconfirmed_upper_cny": round(sum(r["unconfirmed"][1] for r in records), 9),
        "extra_model_calls": 0,
        "extra_local_calls": dict(changed),
        "mean_extra_seconds": round(mean(r["extra_seconds"] for r in records), 5),
        "neutralized_drafts": sum(r["before"]["reply_draft"] != r["after"]["reply_draft"] for r in records),
        "operational_abstentions": sum(bool(r["status"]) for r in records),
    }


def compare(a):
    cfg, inputs, contract = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    keys = [r["id"] for r in inputs]
    gold = {r["id"]: r for r in read_rows(a.m8_dir / "calibration-gold.jsonl")}
    archive = a.phase == "archive"
    parent = a.m8_dir / "reference/calibration" if archive else a.work_dir / "fresh"
    if set(gold) != set(keys) or {f.name for f in (parent / "Agent").glob("*.json")} != {
        k.replace("/", "_") + ".json" for k in keys
    }:
        raise ValueError("The complete paired development panel is required.")
    if (
        archive
        and reference_digest(parent, keys)
        != load(ROOT / "docs/m8-preregistration.json")["reference_decisions_sha256"]
    ):
        raise ValueError("The archived hardened reference changed.")
    lock = load(parent / "run-contract.json")
    if (
        any(lock["contract"].get(k) != v for k, v in contract.items())
        or sha256(canonical(lock["contract"])).hexdigest() != lock["hash"]
    ):
        raise ValueError("Shared model or corpus identity changed.")
    out = a.work_dir / "comparisons" / a.phase
    policy = {
        "ranking_sha256": checksum(ROOT / "scripts/triage_candidates.py"),
        "method_sha256": checksum(ROOT / "docs/candidate-method.md"),
        "baseline": lock["hash"],
        "rank_files": not a.duplicates_only,
        "rank_duplicates": not a.files_only,
    }
    if a.files_only or a.duplicates_only:
        out = out.with_name(out.name + ("-files" if a.files_only else "-duplicates"))
    tag = study_lock(out, policy)
    encoder = None if a.verify else Encoder(a.m2_dir / "bge")
    records = []
    try:
        with ro(a.m1_dir / "model-ledger.sqlite") as db:
            for repo in cfg["repositories"]["main"]:
                repository = Repository.load(a.m2_dir, repo, encoder) if encoder else None
                for initial in inputs:
                    k = initial["id"]
                    owner, number = k.split("#")
                    if owner != repo:
                        continue
                    row = gold[k]
                    when = row["as_of"]
                    path = case_path(parent, "Agent", k)
                    raw = load(path)
                    expected = ("m8/" if archive else "candidate-dev/") + lock["hash"] + "/Agent/" + k
                    if raw["billed_run"] != expected:
                        raise ValueError("Unexpected prefix receipt identity.")
                    audit_evidence(parent, raw, k, when)
                    base = at_deadline(raw, cfg["runner"]["wall_seconds"])
                    dest = case_path(out, "cases", k)
                    if not dest.exists():
                        if a.verify:
                            raise ValueError("A paired case is missing.")
                        if repository.issues.rows[int(number)]["created"] != when:
                            raise ValueError("Gold clock differs from historical issue creation time.")
                        start = monotonic()
                        end = start + max(
                            0,
                            cfg["runner"]["wall_seconds"]
                            - (base["elapsed_seconds"] or cfg["runner"]["wall_seconds"]),
                        )
                        replay = Replay(out / "replay", tag + "/" + k)
                        result = enhance(
                            base,
                            parent / "replay",
                            replay,
                            Tools(repository, when),
                            initial,
                            int(number),
                            end,
                            rank_files=policy["rank_files"],
                            rank_duplicates=policy["rank_duplicates"],
                        )
                        elapsed = monotonic() - start
                        total = (
                            base["elapsed_seconds"] + elapsed if base["elapsed_seconds"] is not None else None
                        )
                        final = at_deadline(
                            {**result, "elapsed_seconds": total}, cfg["runner"]["wall_seconds"]
                        )
                        write_json(
                            dest,
                            {
                                "id": k,
                                "baseline_sha256": checksum(path),
                                "answer": final["answer"],
                                "extra_seconds": elapsed,
                                "searches": result.get("candidate_searches", []),
                                "status": final.get("case_status"),
                            },
                        )
                    saved = load(dest)
                    if saved["id"] != k or saved["baseline_sha256"] != checksum(path):
                        raise ValueError("Paired case no longer has the same input.")
                    actions = verified_actions(base, parent / "replay", repo, when)
                    for op in saved["searches"]:
                        obj = verified_object(out / "replay", op["result_sha256"], repo, when)
                        if op["refs"] != list(evidence_from(obj)):
                            raise ValueError("Additional lookup references differ.")
                        if obj.get("ok"):
                            actions.append((op["name"], obj["data"]))
                    refs = {
                        ref: v
                        for _, d in actions
                        for ref, v in evidence_from({"ok": True, "data": d}).items()
                    }
                    ans = saved["answer"]
                    if (
                        not FINISH_VALIDATOR.is_valid({"as_of": when, **ans})
                        or set(ans["evidence_refs"]) - refs.keys()
                    ):
                        raise ValueError("Delivered comparison output is ungrounded.")
                    for field, index, name in (("files", 1, "path"), ("duplicates", 0, "issue")):
                        if any(refs.get(v["evidence"], (None, None))[index] != v[name] for v in ans[field]):
                            raise ValueError("A candidate cites a different evidence owner.")
                    records.append(
                        {
                            "gold": row,
                            "before": base["answer"],
                            "after": ans,
                            "base_seconds": base["elapsed_seconds"],
                            "extra_seconds": saved["extra_seconds"],
                            "searches": saved["searches"],
                            "status": saved["status"],
                            "calls": raw.get("rounds", len(raw["trace"])),
                            "fee": bill(db, cfg["model"], raw),
                            "unconfirmed": unconfirmed(db, raw["billed_run"]),
                        }
                    )
    finally:
        if encoder:
            encoder.close()
    return {"phase": a.phase, "paired_contract": policy, **summarize(records)}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=("fresh", "archive"))
    for field in ("m1", "m2", "m8", "work"):
        p.add_argument("--" + field + "-dir", type=Path, required=True)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--files-only", action="store_true")
    group.add_argument("--duplicates-only", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--report", type=Path, required=True)
    a = p.parse_args()
    if a.work_dir.resolve().is_relative_to(ROOT) and not a.work_dir.resolve().is_relative_to(ROOT / ".local"):
        p.error("Use a private directory for case data.")
    result = compare(a)
    if a.verify:
        if result != load(a.report):
            raise ValueError("Verified measurements differ from the report.")
    else:
        write_json(a.report, result)
    print(result["metrics"])
    print(result["proposed_default"])
