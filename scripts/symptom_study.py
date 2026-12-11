"""Run and audit paired, metered duplicate comparison on two fixed development panels."""

import argparse
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
from hashlib import sha256
from pathlib import Path
from statistics import mean
from threading import Event
from time import monotonic

from candidate_dev_runs import panel
from dev_metrics import interval
from duplicate_symptoms import accepted_answer, compare, decision
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository, Tools, canonical
from m3_agent import Replay, evidence_from
from m3_pilot import checksum
from m8_data import read_rows
from m8_metrics import audit_evidence
from m8_reference import case_path
from m9_agent import delivery
from m9_verify import ro
from model_identity import verify_model_window
from pilot_billing import unconfirmed
from study_engine import ROOT, StudyClient, study_lock
from study_io import stable_io
from study_report import at_deadline, bill
from study_transport import StudyBailian
from symptom_panel import confirmation
from triage_candidates import enhance, verified_actions, verified_object


def evidence(base, store, extras, repo, when):
    actions = verified_actions(base, store, repo, when)
    for folder, ops in extras:
        for op in ops:
            obj = verified_object(folder, op["result_sha256"], repo, when)
            if op["refs"] != list(evidence_from(obj)):
                raise ValueError("Lookup references changed.")
            if obj.get("ok"):
                actions.append((op["name"], obj["data"]))
    return {ref: v for _, data in actions for ref, v in evidence_from({"ok": True, "data": data}).items()}


def collect_case(parent, out, tag, row, repository, cfg, client):
    key = row["id"]
    repo, n = key.split("#")
    number = int(n)
    dest = case_path(out, "cases", key)
    if dest.exists():
        return
    path = case_path(parent, "Agent", key)
    original = load(path)
    seconds = cfg["runner"]["wall_seconds"]
    before = at_deadline(original, seconds)
    when = repository.issues.rows[number]["created"]
    box = Tools(repository, when)
    run = "symptom-judge/" + tag + "/" + key
    start = monotonic()
    end = start + max(
        0, seconds - (before["elapsed_seconds"] if before["elapsed_seconds"] is not None else seconds)
    )
    replay = Replay(out / "replay", run)
    store = parent / "replay"
    base = enhance(before, store, replay, box, row, number, end, rank_duplicates=False)
    info = compare(base, store, replay, box, row, number, end, cfg, client, run)
    refs = evidence(
        before, store, [(replay.folder, base.get("candidate_searches", []) + info["searches"])], repo, when
    )
    answer = accepted_answer(base, info, refs, when, repo)
    elapsed = monotonic() - start
    total = before["elapsed_seconds"] + elapsed if before["elapsed_seconds"] is not None else None
    delivered = at_deadline({**base, "answer": answer, "elapsed_seconds": total}, seconds)
    write_json(
        dest,
        {
            "id": key,
            "baseline_sha256": checksum(path),
            "gold_clock": when,
            "info": info,
            "file_answer": base["answer"],
            "file_searches": base.get("candidate_searches", []),
            "answer": delivered["answer"],
            "elapsed": elapsed,
            "status": delivered.get("case_status"),
            "run": run,
        },
    )


def load_case(db, cfg, row, gold, parent, out, tag):
    key, when = row["id"], gold["as_of"]
    repo, n = key.split("#")
    saved = load(case_path(out, "cases", key))
    path = case_path(parent, "Agent", key)
    prefix = load(path)
    timer = cfg["runner"]["wall_seconds"]
    raw = at_deadline(prefix, timer)
    info = saved["info"]
    run = "symptom-judge/" + tag + "/" + key
    if (
        saved["id"] != key
        or saved["baseline_sha256"] != checksum(path)
        or saved["gold_clock"] != when
        or saved["run"] != run
    ):
        raise ValueError("Paired evidence or issue identity differs.")
    audit_evidence(parent, raw, key, when)
    refs = evidence(
        raw, parent / "replay", [(out / "replay", saved["file_searches"] + info["searches"])], repo, when
    )
    if any(refs.get(f"issue#{issue}") != (issue, None) for issue in info["pool"]):
        raise ValueError("Unaudited shortlist item.")
    event = info["event"]
    if event:
        if event["step"] != len(raw["trace"]) + 1 or event["step"] > cfg["runner"]["max_steps"]:
            raise ValueError("Comparison exceeded the model call cap.")
        if (
            raw["tokens"] + event["prompt_tokens"] + event["completion_tokens"]
            > cfg["runner"]["token_budget"]
        ):
            raise ValueError("Comparison exceeded the token cap.")
        receipt = db.execute(
            "SELECT payload_sha,result_json FROM agent_calls WHERE run=? AND turn=? AND state='done'",
            (run, event["step"]),
        ).fetchone()
        if not receipt or receipt[0] != info["request_sha256"]:
            raise ValueError("Missing matching judge receipt.")
        paid = json.loads(receipt[1])
        kind, issue = decision(paid, info["shown"], [{"issue": x} for x in info["pool"]])
        if (kind, issue) != (info["reason"], info["issue"]) and (info["reason"], info["issue"]) != (
            "deadline",
            None,
        ):
            raise ValueError("The paid response does not give the stored judgment.")
        if any(paid[k] != event[k] for k in ("cny_ceiling", "prompt_tokens", "completion_tokens", "elapsed")):
            raise ValueError("Judge usage differs.")
    provisional = {**raw, "answer": saved["file_answer"]}
    answer = accepted_answer(provisional, info, refs, when, repo)
    elapsed = raw["elapsed_seconds"]
    final = at_deadline(
        {
            **provisional,
            "answer": answer,
            "elapsed_seconds": elapsed + saved["elapsed"] if elapsed is not None else None,
        },
        timer,
    )
    if final["answer"] != saved["answer"] or final.get("case_status") != saved["status"]:
        raise ValueError("Delivered decision differs.")
    original_review = delivery(raw, parent / "replay", {"repo": repo, "issue": int(n), "created": when})[
        "review_issue"
    ]
    review = original_review["issue"] if original_review else None
    before = [v["issue"] for v in raw["answer"]["duplicates"][:5]]
    after = [v["issue"] for v in final["answer"]["duplicates"][:5]]
    original_visible = before or ([review] if review else [])
    proposed = info["issue"] if info["reason"] in {"same", "review"} and not saved["status"] else None
    expanded = original_visible or ([proposed] if proposed else [])
    fbase = bill(db, cfg["model"], prefix)
    fextra = bill(
        db,
        cfg["model"],
        {
            "billed_run": run,
            "rounds": int(bool(event)),
            "cny_ceiling": event["cny_ceiling"] if event else 0.0,
        },
    )
    pending = unconfirmed(db, run)
    pending_base = unconfirmed(db, prefix["billed_run"])
    return {
        "gold": gold,
        "before": before,
        "after": after,
        "old_review": original_visible,
        "new_review": expanded,
        "pool": info["pool"],
        "reason": info["reason"],
        "called": bool(event),
        "seconds": saved["elapsed"],
        "base_seconds": elapsed,
        "base_cny": fbase,
        "extra_cny": fextra,
        "pending": pending,
        "pending_base": pending_base,
        "file_hits": [f["path"] for f in final["answer"]["files"]],
        "lookups": [x["name"] for x in info["searches"]],
    }


def metrics(rows):
    result = {
        "issues": len(rows),
        "reasons": dict(sorted(Counter(r["reason"] for r in rows).items())),
        "judge_calls": sum(r["called"] for r in rows),
        "lookups": dict(sorted(Counter(t for r in rows for t in r["lookups"]).items())),
    }
    positive = [r for r in rows if r["gold"]["duplicate_gold"]]
    negative = [r for r in rows if r["gold"]["negative"]]
    result["pool_contains_gold"] = [
        sum(r["gold"]["duplicate_gold"] in r["pool"] for r in positive),
        len(positive),
    ]
    for name, old, new in (("auto", "before", "after"), ("visible_with_review", "old_review", "new_review")):
        old_tp = [r["gold"]["duplicate_gold"] in r[old] for r in positive]
        new_tp = [r["gold"]["duplicate_gold"] in r[new] for r in positive]
        old_fp = [bool(r[old]) for r in negative]
        new_fp = [bool(r[new]) for r in negative]
        change = [int(b) - int(a) for a, b in zip(old_tp, new_tp)]
        result[name] = {
            "hits": [sum(old_tp), sum(new_tp), len(positive)],
            "negative_flagged": [sum(old_fp), sum(new_fp), len(negative)],
            "new_hits": change.count(1),
            "lost_hits": change.count(-1),
            "delta_recall_95": interval(change, "duplicate-symptoms-v1/" + name),
            "added_negative": sum(new_fp) - sum(old_fp),
        }
    timed = [r for r in rows if r["base_seconds"] is not None]
    result["latency"] = {
        "timed": len(timed),
        "baseline_mean_s": round(mean(r["base_seconds"] for r in timed), 4),
        "combined_mean_s": round(mean(r["base_seconds"] + r["seconds"] for r in timed), 4),
    }
    for k in ("base_cny", "extra_cny"):
        result[k] = round(sum(r[k] for r in rows), 9)
    result["mean_combined_cny"] = round((result["base_cny"] + result["extra_cny"]) / len(rows), 9)
    result["unconfirmed"] = [
        sum(r[k][0] for r in rows for k in ("pending", "pending_base")),
        round(sum(r[k][1] for r in rows for k in ("pending", "pending_base")), 9),
    ]
    files = [r for r in rows if r["gold"].get("files_gold")]
    if files:
        result["combined_files_at_5"] = [
            sum(bool(set(r["file_hits"][:5]) & set(r["gold"]["files_gold"])) for r in files),
            len(files),
        ]
    return result


def main(a):
    cfg, primary, parent_contract = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    _, secondary, other_gold, other_contract = confirmation(a.m1_dir, a.m2_dir, a.m8_dir)
    primary_gold = {r["id"]: r for r in read_rows(a.m8_dir / "calibration-gold.jsonl")}
    phases = (
        ("primary", primary, primary_gold, "fresh", parent_contract, "candidate-dev"),
        ("confirmation", secondary, other_gold, "confirmation", other_contract, "symptom-prefix"),
    )
    verify_model_window(cfg)
    provider, encoder = None, None
    report = {}
    stopped = Event()
    try:
        if not a.verify:
            key = os.environ.get("DASHSCOPE_API_KEY") or getpass("Run credential: ")
            provider = StudyBailian(cfg, a.m1_dir, key)
            encoder = Encoder(a.m2_dir / "bge")
        for phase, inputs, gold, name, expected, namespace in phases:
            parent = a.work_dir / name
            prefix_lock = load(parent / "run-contract.json")
            if (
                any(prefix_lock["contract"].get(k) != v for k, v in expected.items())
                or sha256(canonical(prefix_lock["contract"])).hexdigest() != prefix_lock["hash"]
            ):
                raise ValueError("Prefix contract changed.")
            out = a.work_dir / ("symptoms-" + phase)
            tag = study_lock(
                out,
                {
                    "prefix": prefix_lock["hash"],
                    "method": checksum(ROOT / "docs/duplicate-symptom-method.md"),
                    "code": checksum(ROOT / "scripts/duplicate_symptoms.py"),
                    "file_code": checksum(ROOT / "scripts/triage_candidates.py"),
                    "cohort": sha256(canonical(sorted(r["id"] for r in inputs))).hexdigest(),
                },
            )
            for row in inputs:
                if (
                    load(case_path(parent, "Agent", row["id"]))["billed_run"]
                    != f"{namespace}/{prefix_lock['hash']}/Agent/{row['id']}"
                ):
                    raise ValueError("Prefix receipt belongs to another run.")
            if provider:
                client = StudyClient(provider, stopped)
                with stable_io(), ThreadPoolExecutor(max_workers=a.workers) as workers:
                    for repo in cfg["repositories"]["main"]:
                        repository = Repository.load(a.m2_dir, repo, encoder)
                        futures = [
                            workers.submit(collect_case, parent, out, tag, row, repository, cfg, client)
                            for row in inputs
                            if row["id"].split("#")[0] == repo
                        ]
                        for future in futures:
                            future.result()
                        print(phase, repo, len(futures), "cases", flush=True)
            with ro(a.m1_dir / "model-ledger.sqlite") as db:
                rows = [load_case(db, cfg, row, gold[row["id"]], parent, out, tag) for row in inputs]
            report[phase] = {"contract": tag, **metrics(rows)}
    finally:
        stopped.set()
        if encoder:
            encoder.close()
        if provider:
            provider.close()
    report["adopt_automatic"] = all(
        report[p]["auto"]["hits"][1] > report[p]["auto"]["hits"][0]
        and report[p]["auto"]["added_negative"] <= 0.03 * report[p]["auto"]["negative_flagged"][2]
        for p, *_ in phases
    )
    report["adopt_review"] = all(
        report[p]["visible_with_review"]["hits"][1] > report[p]["visible_with_review"]["hits"][0]
        and report[p]["visible_with_review"]["added_negative"]
        <= 0.12 * report[p]["visible_with_review"]["negative_flagged"][2]
        for p, *_ in phases
    )
    if a.verify:
        if load(a.report) != report:
            raise ValueError("Verified result differs from report.")
    else:
        write_json(a.report, report)
    for p, *_ in phases:
        print(p, report[p]["auto"], report[p]["visible_with_review"], flush=True)
    print("adopt auto", report["adopt_automatic"], "adopt review", report["adopt_review"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("m1", "m2", "m8", "work"):
        parser.add_argument("--" + field + "-dir", required=True, type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if args.work_dir.resolve().is_relative_to(ROOT) and not args.work_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        parser.error("Store case-level traces in a private data directory.")
    main(args)
