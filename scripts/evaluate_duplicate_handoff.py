"""Score automatic duplicate flags and preserved human-review links on four paired development runs."""

import argparse
from hashlib import sha256
from pathlib import Path

from candidate_dev_runs import panel
from duplicate_handoff import separate_review
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import read_rows
from m8_metrics import audit_evidence
from m8_protocol import reference_digest
from m8_reference import case_path
from study_engine import ROOT
from study_report import at_deadline
from symptom_panel import confirmation
from symptom_study import evidence


def score(parent, rows, gold, seconds, retest=None):
    items = []
    for row in rows:
        k = row["id"]
        before = at_deadline(load(case_path(parent, "Agent", k)), seconds)
        repo, _ = k.split("#")
        g = gold[k]
        when = g["as_of"]
        store = retest if retest and before.get("reused_pilot") else parent
        audit_evidence(store, before, k, when)
        refs = evidence(before, store / "replay", [], repo, when)
        updated, review = separate_review(before, refs, when, repo)
        original = [v["issue"] for v in before["answer"]["duplicates"]]
        auto = [v["issue"] for v in updated["duplicates"]]
        visible = [*auto, *(r["issue"] for r in review)]
        if (
            original != visible
            or updated["files"] != before["answer"]["files"]
            or updated["label"] != before["answer"]["label"]
        ):
            raise ValueError("The handoff lost a link or changed an unrelated field.")
        items.append((original, auto, review, visible, g))
    positives = [r for r in items if r[-1]["duplicate_gold"]]
    negatives = [r for r in items if r[-1]["negative"]]
    hits = [sum(r[-1]["duplicate_gold"] in r[c][:5] for r in positives) for c in (0, 1, 3)]
    flagged = [sum(bool(r[c]) for r in negatives) for c in (0, 1, 3)]
    return {
        "issues": len(rows),
        "positive": len(positives),
        "negative": len(negatives),
        "old_automatic_hits": hits[0],
        "automatic_hits": hits[1],
        "visible_old_candidate_hits": hits[2],
        "old_negative_flagged": flagged[0],
        "negative_flagged": flagged[1],
        "visible_negative": flagged[2],
        "issues_moved": sum(bool(r[2]) for r in items),
        "links_moved": sum(len(r[2]) for r in items),
        "newly_flagged_or_queued_issues": sum(bool(r[3]) and not r[0] for r in items),
        "cases_sha256": sha256(canonical(sorted(r["id"] for r in rows))).hexdigest(),
    }


def measure(a):
    cfg, primary, _ = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    _, secondary, other_gold, _ = confirmation(a.m1_dir, a.m2_dir, a.m8_dir)
    primary_gold = {r["id"]: r for r in read_rows(a.m8_dir / "calibration-gold.jsonl")}
    full = load(a.m1_dir / "manifests/dev.json")
    full_keys = set(full)
    gold = {
        f"{r['repo']}#{r['number']}": {
            "as_of": r["created_at"],
            "duplicate_gold": r["duplicate_gold"],
            "negative": not r["duplicate_gold"]
            and not r["duplicate_ambiguous"]
            and r["label_gold"] != "duplicate",
        }
        for r in load(a.m1_dir / "records/dev.json")
        if f"{r['repo']}#{r['number']}" in full_keys
    }
    m8 = a.m8_dir / "reference/calibration"
    if (
        reference_digest(m8, [r["id"] for r in primary])
        != load(ROOT / "docs/m8-preregistration.json")["reference_decisions_sha256"]
    ):
        raise ValueError("Archived M8 prefix changed.")
    sources = load(a.m5_dir / "run-contract.json")
    if sources["hash"] != load(ROOT / "docs/m5-verification.json")["source_contract"]:
        raise ValueError("Archived M5 contract changed.")
    file_hash = sha256()
    for method in ("Agent", "B0", "B1", "B2", "no_code", "no_self_check", "steps4", "steps12"):
        ids = (
            full if method in ("Agent", "B0", "B1", "B2") else load(a.m1_dir / "manifests/dev_ablation.json")
        )
        for k in ids:
            path = case_path(a.m5_dir, method, k)
            file_hash.update((method + "/" + path.name).encode() + b"\0" + bytes.fromhex(checksum(path)))
    if file_hash.hexdigest() != load(ROOT / "docs/m5-verification.json")["predictions_sha256"]:
        raise ValueError("Archived M5 predictions changed.")
    sec = cfg["runner"]["wall_seconds"]
    result = {
        "primary": score(a.work_dir / "fresh", primary, primary_gold, sec),
        "confirmation": score(a.work_dir / "confirmation", secondary, other_gold, sec),
        "archive_m8": score(m8, primary, primary_gold, sec),
        "archive_m5": score(a.m5_dir, [{"id": k} for k in full], gold, sec, a.retest_dir),
    }
    passed = all(
        r["old_automatic_hits"] == r["automatic_hits"] and r["newly_flagged_or_queued_issues"] == 0
        for r in result.values()
    )
    reduction = sum(
        result[n]["old_negative_flagged"] - result[n]["negative_flagged"] for n in ("primary", "confirmation")
    )
    result["adopt_handoff"] = passed and reduction >= 2
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("m1", "m2", "m5", "m8", "work", "retest"):
        p.add_argument("--" + n + "-dir", required=True, type=Path)
    p.add_argument("--verify", action="store_true")
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    result = measure(a)
    if a.verify:
        if load(a.report) != result:
            raise ValueError("Handoff evidence differs.")
    else:
        write_json(a.report, result)
    print(result)
