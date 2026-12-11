"""Rehearse the immutable-prefix file policy on the two product panels and all remaining development cases."""

import argparse
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic

from m1_github import write_json
from m1_probe import load
from m2_snapshot import Snapshots
from m2_tools import Repository, Tools, canonical
from m3_agent import Replay, check_finish, conservative, evidence_from
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from m9_agent import delivery
from repair_backfill import backfill, fill_slots
from repair_history import RepairIndex
from repair_history_study import cases
from study_engine import ROOT, study_lock
from study_report import at_deadline
from triage_candidates import enhance, verified_actions


def explicit_path_coverage(data, panels, records, released):
    from explicit_source import mentions, resolve_paths

    trees = {}
    counts = Counter()
    for group, row, _, _ in panels:
        key = row["id"]
        owner = key.split("#")[0]
        names = mentions(input_text(row), owner)
        if not names:
            continue
        counts["with_a_source_path_expression"] += 1
        if owner not in trees:
            slug = owner.replace("/", "_")
            m2 = data / "m2"
            snap = Snapshots(
                m2 / (slug + ".git"),
                load(m2 / "activity" / (slug + ".json"))["events"],
                m2 / "trees" / slug,
                None,
            )
            trees[owner] = (snap, {})
        snapshot, cache = trees[owner]
        try:
            sha = snapshot.revision(records[key]["created_at"])["commit"]
        except LookupError:
            counts["named_path_without_verified_snapshot"] += 1
            continue
        if sha not in cache:
            cache[sha] = [p for p, _, _ in snapshot.entries(sha, monotonic() + 20)]
        resolved = set(resolve_paths(names, cache[sha]))
        gold = set(records[key]["files_gold"] or [])
        previous = load(case_path(released, group, key))["new"]
        counts.update(
            with_resolved_path=int(bool(resolved)),
            resolved_in_scored_issue=int(bool(resolved and gold)),
            named_gold=int(bool(resolved & gold)),
            named_gold_among_old_misses=int(
                bool(resolved & gold) and not bool(gold.intersection(previous))
            ),
        )
    return dict(counts)


def audit(data, collect, explicit=False):
    released = data / "retrieval-depth" / "protected"
    root = data / "explicit-source" if explicit else released
    panels = list(cases(data))
    manifest = load(data / "m1/manifests/dev.json")
    if len(set(manifest)) != len(manifest):
        raise ValueError("Unexpected repeated development member.")
    used = {row["id"] for _, row, __, ___ in panels}
    others = sorted(set(manifest) - used)
    initial = load(data / "m1/inputs/dev.json")
    panels.extend(
        (
            "additional",
            {"id": k, **input_text(initial[k])},
            data / "m5",
            released / "m5-baseline",
        )
        for k in others
    )
    contract = {
        "method": checksum(ROOT / "docs/repair-backfill-method.md"),
        "policy": checksum(ROOT / "scripts/repair_backfill.py"),
        "first_stage": load(data / "retrieval-depth/files/run-contract.json")["hash"],
        "additional": sha256(canonical(others)).hexdigest(),
        "m5": checksum(data / "m5/run-contract.json"),
    }
    if explicit:
        from explicit_source import ExplicitSourceIndex

        contract.update(
            path_method=checksum(ROOT / "docs/explicit-source-method.md"),
            resolver=checksum(ROOT / "scripts/explicit_source.py"),
            released=load(released / "run-contract.json")["hash"],
        )
    tag = study_lock(root, contract)
    first_stage = contract.get("released", tag)
    groups = {}
    changes = []
    gold = {f"{r['repo']}#{r['number']}": r for r in load(data / "m1/records/dev.json")}
    active = None
    for i, (group, row, parent, prior_store) in enumerate(
        sorted(panels, key=lambda t: t[1]["id"]), 1
    ):
        key = row["id"]
        owner, num = key.split("#")
        source = case_path(parent, "Agent", key)
        dest = case_path(root, group, key)
        if collect and not dest.exists():
            if owner != active:
                slug = owner.replace("/", "_")
                store = data / "m2"
                snapshot = Snapshots(
                    store / (slug + ".git"),
                    load(store / "activity" / (slug + ".json"))["events"],
                    store / "trees" / slug,
                    None,
                )
                repo = Repository(None, snapshot, owner)
                index = (
                    ExplicitSourceIndex(snapshot, owner)
                    if explicit
                    else RepairIndex(snapshot)
                )
                clock = {
                    r["number"]: r["created"]
                    for r in read_rows(store / "histories" / (slug + ".jsonl"))
                }
                active = owner
            when = clock[int(num)]
            box = Tools(repo, when)
            raw = at_deadline(load(source), 120)
            original_store = (
                data / "m3-retest"
                if group == "additional" and raw.get("reused_pilot")
                else parent
            ) / "replay"
            old_m5_guard = False
            if group == "additional":
                refs = {
                    k: v
                    for _, x in verified_actions(raw, original_store, owner, when)
                    for k, v in evidence_from({"ok": True, "data": x}).items()
                }
                clean, errors, dropped = check_finish(
                    {"as_of": when, **raw["answer"]}, refs, when, owner
                )
                if errors or dropped or clean != raw["answer"]:
                    raw = {
                        **raw,
                        "answer": conservative(),
                        "case_status": "archived_format_abstention",
                    }
                    old_m5_guard = True
                start = monotonic()
                rem = max(
                    0,
                    120
                    - (
                        raw["elapsed_seconds"]
                        if raw["elapsed_seconds"] is not None
                        else 120
                    ),
                )
                deployed = enhance(
                    raw,
                    original_store,
                    Replay(
                        prior_store / "replay", "m5-files/" + first_stage + "/" + key
                    ),
                    box,
                    input_text(row),
                    int(num),
                    start + rem,
                    rank_duplicates=False,
                )
                budget = max(0, rem - (monotonic() - start))
            else:
                old = load(case_path(prior_store, "cases", key))
                if old["baseline_sha256"] != checksum(source):
                    raise ValueError("Baseline prefix differs.")
                answer = old["answer"] if group == "main" else old["file_answer"]
                ops = old["searches"] if group == "main" else old["file_searches"]
                deployed = {**raw, "answer": answer, "candidate_searches": ops}
                budget = max(
                    0,
                    120
                    - (
                        raw["elapsed_seconds"]
                        if raw["elapsed_seconds"] is not None
                        else 120
                    )
                    - sum(s["seconds"] for s in ops),
                )
            start = monotonic()
            out = backfill(
                raw,
                deployed,
                box,
                input_text(row),
                index,
                Replay(root / "replay", "keep/" + tag + "/" + key),
                original_store,
                prior_store / "replay",
                start + budget,
            )
            secs = monotonic() - start
            before, after = deployed["answer"], out["answer"]
            if after["files"][: len(before["files"])] != before["files"]:
                raise ValueError("Previously delivered files changed.")
            if any(
                after[k] != before[k]
                for k in before
                if k not in {"files", "evidence_refs"}
            ):
                raise ValueError("An unrelated field changed.")
            # Serve every archived/additional tool object through the real delivery adapter.
            ops = out.get("candidate_searches", [])
            old_ops = deployed.get("candidate_searches", [])
            objdir = root / "replay" / "objects"
            objdir.mkdir(parents=True, exist_ok=True)
            for op in old_ops:
                h = op["result_sha256"]
                if not (objdir / h).exists():
                    prev = prior_store / "replay" / "objects" / h
                    if checksum(prev) != h:
                        raise ValueError("Invalid earlier supplemental receipt.")
                    try:
                        os.link(prev, objdir / h)
                    except OSError:
                        Replay.write(objdir / h, prev.read_bytes())
            product = delivery(
                out,
                original_store,
                {"repo": owner, "issue": int(num), "created": when},
                candidate_replay=root / "replay",
            )
            for f in after["files"][len(before["files"]) :]:
                if f["evidence"] not in after["evidence_refs"] or not any(
                    "/blob/" in link and f["path"] + "#L" in link
                    for link in product["links"]
                ):
                    raise ValueError("The App did not expose the added file link.")
            new = [f["path"] for f in after["files"]]
            previous = [f["path"] for f in before["files"]]
            if not explicit and group != "additional":
                earlier = load(case_path(data / "retrieval-depth/files", group, key))
                expected = fill_slots(
                    [{"path": n} for n in previous],
                    [{"path": n} for n in earlier["new"]],
                )
                if new != [f["path"] for f in expected]:
                    raise ValueError(
                        "Normal entry point differs from the predeclared merger."
                    )
            if explicit:
                reference = load(case_path(released, group, key))
                if (reference["old"], reference["prefix"], reference["contract"]) != (
                    previous,
                    checksum(source),
                    first_stage,
                ):
                    raise ValueError("The previously delivered baseline differs.")
            write_json(
                dest,
                {
                    "id": key,
                    "contract": tag,
                    "prefix": checksum(source),
                    "old": previous,
                    **({"released": reference["new"]} if explicit else {}),
                    "new": new,
                    "extra_reads": len(ops) - len(old_ops),
                    "extra_seconds": round(secs, 5),
                    "old_m5_guard": old_m5_guard,
                },
            )
            if i % 100 == 0:
                print(i, "protected App cases", flush=True)
        if collect:
            continue
        record = load(dest)
        if record["contract"] != tag or record["prefix"] != checksum(source):
            raise ValueError("Protected case differs.")
        old = record["old"]
        new = record["new"]
        if new[: len(old)] != old or len(new) > max(2, len(old)):
            raise ValueError("Publication displaces an existing file.")
        if explicit:
            reference = load(case_path(released, group, key))
            if (
                reference["contract"] != first_stage
                or reference["new"] != record["released"]
            ):
                raise ValueError("Saved comparison differs from the released worker.")
            old = reference["new"]
        paths = set(gold[key]["files_gold"] or [])
        s = groups.setdefault(group, Counter())
        s.update(
            issues=1,
            scored=int(bool(paths)),
            old_paths=len(old),
            new_paths=len(new),
            reads=record["extra_reads"],
            extra_seconds=record["extra_seconds"],
            archive_guard=int(record["old_m5_guard"]),
        )
        if paths:
            prior = bool(set(old) & paths)
            after = bool(set(new) & paths)
            s.update(
                old_hits=int(prior),
                new_hits=int(after),
                same_count_hits=int(bool(set(new[: len(old)]) & paths)),
                old_first=int(bool(old and old[0] in paths)),
                new_first=int(bool(new and new[0] in paths)),
                lost=int(prior and not after),
                old_matched=len(set(old) & paths),
                new_matched=len(set(new) & paths),
                old_on_gold=len(old),
                new_on_gold=len(new),
            )
            if after and not prior:
                changes.append(
                    {
                        "id": key,
                        "group": group,
                        "rank": next(i for i, p in enumerate(new, 1) if p in paths),
                        "file": next(p for p in new if p in paths),
                    }
                )
    if collect:
        return
    for s in groups.values():
        s["mean_extra_seconds"] = round(s.pop("extra_seconds") / s["issues"], 4)
    product_groups = [groups["main"], groups["confirmation"]]

    def aggregate(name):
        return sum(s[name] for s in product_groups)

    adopt = (
        all(s["lost"] == 0 for s in groups.values())
        and aggregate("new_hits") - aggregate("old_hits") >= 8
        and aggregate("new_paths") - aggregate("old_paths") <= 0.5 * aggregate("issues")
        and aggregate("new_matched") / aggregate("new_on_gold")
        >= aggregate("old_matched") / aggregate("old_on_gold") - 0.05
        and groups["additional"]["new_hits"] >= groups["additional"]["old_hits"] + 2
    )
    result = {"contract": tag, "groups": groups, "adopt": adopt, "gains": changes}
    if explicit:
        result["adopt"] = all(s["lost"] == 0 for s in groups.values()) and bool(changes)
        result["posthoc_path_coverage"] = explicit_path_coverage(
            data, panels, gold, released
        )
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["collect", "score", "verify"])
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--report", type=Path)
    p.add_argument("--explicit-source", action="store_true")
    a = p.parse_args()
    result = audit(a.data, a.mode == "collect", a.explicit_source)
    if a.mode != "collect":
        if not a.report:
            p.error("--report required")
        if a.mode == "score":
            write_json(a.report, result)
        elif result != load(a.report):
            raise ValueError("Protected file report differs.")
        print(result["groups"], "Adopt", result["adopt"])
