"""Score authenticated file delivery from older repairs against the actual deployed answers."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import mean, median
from time import monotonic

from candidate_dev_runs import panel
from m1_github import write_json
from m1_probe import load
from m2_snapshot import Snapshots
from m2_tools import Repository, Tools, canonical
from m3_agent import Replay
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from repair_delivery import supplement
from repair_history import RepairIndex
from study_engine import ROOT, study_lock
from study_report import at_deadline
from symptom_panel import confirmation
from triage_candidates import eligible


def cases(data):
    base = data / "candidate-quality"
    _, primary, _ = panel(data / "m1", data / "m2", data / "m8")
    _, secondary, _, _ = confirmation(data / "m1", data / "m2", data / "m8")
    for group, items, parent, out in (
        ("main", primary, "fresh", "comparisons/fresh-files"),
        ("confirmation", secondary, "confirmation", "symptoms-confirmation"),
    ):
        for row in items:
            yield group, row, base / parent, base / out


def collect(data):
    root = data / "retrieval-depth" / "files"
    entries = list(cases(data))
    tag = study_lock(
        root,
        {
            "precommit": checksum(ROOT / "docs/history-ranking-method.md"),
            "retrieval": checksum(ROOT / "scripts/repair_history.py"),
            "delivery": checksum(ROOT / "scripts/repair_delivery.py"),
            "members": sha256(
                canonical(sorted(row["id"] for _, row, __, ___ in entries))
            ).hexdigest(),
        },
    )
    active = None
    for i, (group, row, parent, old_folder) in enumerate(
        sorted(entries, key=lambda t: t[1]["id"]), 1
    ):
        key = row["id"]
        name, number = key.split("#")
        slug = name.replace("/", "_")
        if active != name:
            store = data / "m2"
            created = {
                r["number"]: r["created"]
                for r in read_rows(store / "histories" / (slug + ".jsonl"))
            }
            snap = Snapshots(
                store / (slug + ".git"),
                load(store / "activity" / (slug + ".json"))["events"],
                store / "trees" / slug,
                None,
            )
            repo = Repository(None, snap, name)
            index = RepairIndex(snap)
            active = name
        dest = case_path(root, group, key)
        old = case_path(old_folder, "cases", key)
        agent = case_path(parent, "Agent", key)
        if dest.exists():
            cached = load(dest)
            if (
                cached["contract"] != tag
                or cached["prior"] != checksum(old)
                or cached["agent"] != checksum(agent)
            ):
                raise ValueError("Cached repair inputs differ.")
            continue
        raw = at_deadline(load(agent), 120)
        previous = load(old)
        if previous["id"] != key or previous["baseline_sha256"] != checksum(agent):
            raise ValueError("Deployed case does not match Agent.")
        answer = previous["answer"] if group == "main" else previous["file_answer"]
        ops = previous["searches"] if group == "main" else previous["file_searches"]
        when = created[int(number)]
        box = Tools(repo, when)
        start = monotonic()
        remaining = max(
            0,
            120
            - (raw["elapsed_seconds"] if raw["elapsed_seconds"] is not None else 120)
            - sum(s["seconds"] for s in ops),
        )
        new = supplement(
            raw,
            {**raw, "answer": answer, "candidate_searches": ops},
            box,
            input_text(row),
            index,
            Replay(root / "replay", "repairs/" + tag + "/" + key),
            parent / "replay",
            old_folder / "replay",
            start + remaining,
        )
        new_paths = [r["path"] for r in new["answer"]["files"]]
        old_paths = [r["path"] for r in answer["files"]]
        start_paths = [r["path"] for r in raw["answer"]["files"]]
        if new_paths[: len(start_paths)] != start_paths or len(new_paths) > max(
            2, len(start_paths)
        ):
            raise ValueError(
                "Repair delivery exceeded allowance or displaced an original file."
            )
        if any(
            new["answer"][k] != answer[k]
            for k in answer
            if k not in {"files", "evidence_refs"}
        ):
            raise ValueError("Repair delivery changed an unrelated decision.")
        new_ops = new.get("candidate_searches", [])[len(ops) :]
        write_json(
            dest,
            {
                "id": key,
                "contract": tag,
                "prior": checksum(old),
                "agent": checksum(agent),
                "old": old_paths,
                "new": new_paths,
                "files": new["answer"]["files"],
                "reads": new_ops,
                "eligible": eligible(raw),
                "seconds": round(monotonic() - start, 5),
            },
        )
        if i % 50 == 0:
            print(i, "file cases persisted", flush=True)


def study(data):
    root = data / "retrieval-depth" / "files"
    gold = {f"{r['repo']}#{r['number']}": r for r in load(data / "m1/records/dev.json")}
    groups = {}
    changes = []
    tag = load(root / "run-contract.json")["hash"]
    for phase in ("main", "confirmation"):
        result = {n: Counter() for n in ("old", "same_count", "new")}
        scored = issues = 0
        reads = []
        times = []
        misses = Counter()
        for group, row, parent, old_folder in cases(data):
            if group != phase:
                continue
            key = row["id"]
            record = load(case_path(root, phase, key))
            if (
                record["contract"] != tag
                or record["agent"] != checksum(case_path(parent, "Agent", key))
                or record["prior"] != checksum(case_path(old_folder, "cases", key))
            ):
                raise ValueError("File case receipt differs.")
            for s in record["reads"]:
                obj = root / "replay" / "objects" / s["result_sha256"]
                if checksum(obj) != s["result_sha256"]:
                    raise ValueError("File evidence digest differs.")
            g = set(gold[key]["files_gold"] or [])
            old = record["old"]
            new = record["new"]
            if g and not (g & set(old)):
                misses["empty" if not old else "nonempty"] += 1
                misses["guard_deferred"] += not record["eligible"]
            issues += 1
            scored += bool(g)
            reads.append(len(record["reads"]))
            times.append(record["seconds"])
            for k, paths in (
                ("old", old),
                ("same_count", new[: len(old)]),
                ("new", new),
            ):
                counts = result[k]
                counts["all_paths"] += len(paths)
                if g:
                    flags = [p in g for p in paths]
                    counts.update(
                        hits=int(any(flags)),
                        first=int(bool(flags and flags[0])),
                        matched=sum(flags),
                        on_gold=len(paths),
                    )
            if g and bool(g & set(old)) != bool(g & set(new)):
                changes.append(
                    {
                        "id": key,
                        "phase": phase,
                        "before": next((p for p in old if p in g), None),
                        "after": next((p for p in new if p in g), None),
                    }
                )
        groups[phase] = {
            "issues": issues,
            "scored": scored,
            **result,
            "baseline_misses": misses,
            "extra_reads": sum(reads),
            "median_seconds": round(median(times), 4),
            "mean_seconds": round(mean(times), 4),
        }
    arms = list(groups.values())

    def precision(v):
        return sum(s[v]["matched"] for s in arms) / sum(s[v]["on_gold"] for s in arms)

    adopt = (
        all(
            s["new"]["hits"] >= s["old"]["hits"]
            and s["same_count"]["hits"] >= s["old"]["hits"]
            for s in arms
        )
        and sum(s["new"]["hits"] - s["old"]["hits"] for s in arms) >= 8
        and precision("new") >= precision("old") - 0.05
        and sum(s["new"]["all_paths"] - s["old"]["all_paths"] for s in arms)
        <= 0.5 * sum(s["issues"] for s in arms)
    )
    return {
        "contract": tag,
        "groups": groups,
        "adopt": adopt,
        "paired_changes": changes,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["collect", "score", "verify"])
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    if a.mode == "collect":
        collect(a.data)
    else:
        stats = study(a.data)
        if not a.report:
            p.error("--report required")
        if a.mode == "score":
            write_json(a.report, stats)
        elif load(a.report) != stats:
            raise ValueError("Historical file report differs.")
        print(stats["groups"], "Adopt", stats["adopt"])
