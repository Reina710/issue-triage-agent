"""Check the frozen one-file fallback against two candidates and the original Agent."""

import argparse
from hashlib import sha256
from pathlib import Path

from candidate_dev_runs import panel
from dev_metrics import interval
from file_delivery import cap_added_files
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_agent import check_finish
from m3_pilot import checksum
from m8_reference import case_path
from m9_agent import delivery
from study_report import at_deadline
from symptom_panel import confirmation
from symptom_study import evidence


def compare(a):
    cfg, primary, _ = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    _, secondary, _, _ = confirmation(a.m1_dir, a.m2_dir, a.m8_dir)
    gold = {f"{r['repo']}#{r['number']}": r for r in load(a.m1_dir / "records/dev.json")}
    output = {}
    for name, rows, raw_name, extra_name in (
        ("primary", primary, "fresh", "comparisons/fresh-files"),
        ("confirmation", secondary, "confirmation", "symptoms-confirmation"),
    ):
        parent, out = a.work_dir / raw_name, a.work_dir / extra_name
        stats = {
            v: {"hits": 0, "first_hits": 0, "matched_paths": 0, "returned_on_gold": 0, "all_paths": 0}
            for v in ("original", "two", "one")
        }
        target_n, lost, changes, unknowns = 0, 0, [], 0
        two_deltas = []
        proof_count, read_count = 0, 0
        for row in rows:
            key = row["id"]
            dest = case_path(parent, "Agent", key)
            saved = load(case_path(out, "cases", key))
            if saved["id"] != key or saved["baseline_sha256"] != checksum(dest):
                raise ValueError("Mismatched prefix.")
            g = gold[key]
            raw = at_deadline(load(dest), cfg["runner"]["wall_seconds"])
            before = raw["answer"]
            after = saved["answer"] if name == "primary" else saved["file_answer"]
            ops = saved["searches"] if name == "primary" else saved["file_searches"]
            refs = evidence(raw, parent / "replay", [(out / "replay", ops)], g["repo"], g["created_at"])
            limited = cap_added_files(before, after, 1)
            checked, errors, removed = check_finish(
                {"as_of": g["created_at"], **limited}, refs, g["created_at"], g["repo"]
            )
            if checked != limited or errors or removed:
                raise ValueError("File shortlist failed finish verification.")
            job = {"repo": g["repo"], "created": g["created_at"], "issue": g["number"]}
            product = delivery({**raw, "answer": after, "candidate_searches": ops}, parent / "replay", job,
                               candidate_replay=out / "replay")
            proofs = product["duplicate_evidence"]
            if ([p["issue"] for p in proofs] != [d["issue"] for d in before["duplicates"]]
                    or product["answer"]["duplicates"] != before["duplicates"]
                    or len(product["links"]) != len(set(after["evidence_refs"]))
                    or product["answer"]["label"] != before["label"]):
                raise ValueError("App outputs differ from the paired predictions or their grounded links.")
            proof_count += len(proofs)
            read_count += sum(p["read"] for p in proofs)
            hits = {}
            for key_, ans in (("original", before), ("two", after), ("one", limited)):
                paths = [f["path"] for f in ans["files"][:5]]
                stats[key_]["all_paths"] += len(paths)
                if g["files_gold"]:
                    flags = [p in g["files_gold"] for p in paths]
                    hits[key_] = any(flags)
                    stats[key_]["hits"] += any(flags)
                    stats[key_]["first_hits"] += bool(flags and flags[0])
                    stats[key_]["matched_paths"] += sum(flags)
                    stats[key_]["returned_on_gold"] += len(flags)
            if hits:
                target_n += 1
                changes.append(int(hits["one"]) - int(hits["original"]))
                two_deltas.append(int(hits["two"]) - int(hits["original"]))
                lost += hits["two"] and not hits["one"]
            else:
                unknowns += 1
        output[name] = {
            "issues": len(rows),
            "scored": target_n,
            "without_file_gold": unknowns,
            **stats,
            "issue_hits_lost_by_cap": lost,
            "one_minus_original_95": interval(changes, "single-fallback/" + name),
            "two_minus_original_95": interval(two_deltas, "candidate-dev-paired-v1/files"),
            "app_duplicate_links": proof_count, "app_duplicate_links_read": read_count,
            "cases_sha256": sha256(canonical(sorted(r["id"] for r in rows))).hexdigest(),
        }
    arms = list(output.values())

    def extra_unmatched(r):
        return (
            r["two"]["returned_on_gold"]
            - r["two"]["matched_paths"]
            - r["one"]["returned_on_gold"]
            + r["one"]["matched_paths"]
        )

    output["adopt_one"] = (
        all(r["issue_hits_lost_by_cap"] == 0 for r in arms) and sum(map(extra_unmatched, arms)) > 0
    )
    return output


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("m1", "m2", "m8", "work"):
        p.add_argument("--" + n + "-dir", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    p.add_argument("--verify", action="store_true")
    a = p.parse_args()
    stats = compare(a)
    if a.verify:
        if load(a.report) != stats:
            raise ValueError("File cap report differs.")
    else:
        write_json(a.report, stats)
    print(stats)
