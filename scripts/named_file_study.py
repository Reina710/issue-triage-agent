"""Replay the released files and receipts before appending one source verified from the issue text."""

import argparse
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic

from delivery import bounded_evidence
from m1_github import write_json
from m1_probe import load
from m2_snapshot import Snapshots
from m2_tools import Repository, Tools
from m3_agent import Replay, conservative, evidence_from
from m3_pilot import checksum
from m8_data import input_text
from m8_reference import case_path
from m9_agent import delivery
from named_file import append_named
from repair_history_study import cases
from study_engine import ROOT, study_lock
from study_report import at_deadline
from triage_candidates import enhance, verified_object


def copy_receipt(folder, h, dest):
    path = dest / "objects" / h
    if not path.exists():
        src = folder / "objects" / h
        if checksum(src) != h:
            raise ValueError("Archived source receipt differs.")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, path)
        except FileExistsError:
            pass
        except OSError:
            Replay.write(path, src.read_bytes())


def released_answer(
    base, original_ops, previous_store, protected, receipt, k, repo, when, private
):
    old = [v["path"] for v in base["files"]]
    if old != receipt["old"] or receipt["new"][: len(old)] != old:
        raise ValueError("Released file prefix differs.")
    ops = list(original_ops)
    for op in ops:
        copy_receipt(previous_store, op["result_sha256"], private)
    if old == receipt["new"]:
        return base, ops
    tag = receipt["contract"]
    directory = (
        protected
        / "replay/calls"
        / sha256(("keep/" + tag + "/" + k).encode()).hexdigest()
    )
    seen = {}
    for pointer in directory.iterdir():
        h = pointer.read_text("ascii")
        obj = verified_object(protected / "replay", h, repo, when)
        if obj.get("ok") and obj["data"].get("path"):
            d = obj["data"]
            seen[d["path"]] = d["ref"]
            copy_receipt(protected / "replay", h, private)
            ops.append(
                {
                    "name": "read_file",
                    "result_sha256": h,
                    "refs": list(evidence_from(obj)),
                }
            )
    files = [
        *base["files"],
        *(
            {"path": path, "evidence": seen[path]}
            for path in receipt["new"][len(old) :]
        ),
    ]
    refs = [f["evidence"] for f in [*base["duplicates"], *files]] + base[
        "evidence_refs"
    ]
    answer, _ = bounded_evidence(
        {**base, "files": files, "evidence_refs": list(dict.fromkeys(refs))}
    )
    return answer, ops


def run(data, collect):
    root = data / "named-file/app"
    protected = data / "retrieval-depth/protected"
    original_tag = load(protected / "run-contract.json")["hash"]
    tag = study_lock(
        root,
        {
            "method": checksum(ROOT / "docs/named-file-method.md"),
            "worker": checksum(ROOT / "scripts/named_file.py"),
            "resolver": checksum(ROOT / "scripts/explicit_source.py"),
            "released": original_tag,
        },
    )
    groups, changes = {}, []
    gold = {f"{r['repo']}#{r['number']}": r for r in load(data / "m1/records/dev.json")}
    inputs = load(data / "m1/inputs/dev.json")
    items = list(cases(data))
    included = {row["id"] for _, row, _, _ in items}
    items.extend(
        (
            "additional",
            {"id": k, **input_text(inputs[k])},
            data / "m5",
            protected / "m5-baseline",
        )
        for k in sorted(set(load(data / "m1/manifests/dev.json")) - included)
    )
    active = None
    for group, row, parent, previous in sorted(items, key=lambda t: t[1]["id"]):
        k = row["id"]
        repo, num = k.split("#")
        n = int(num)
        when = gold[k]["created_at"]
        archived = case_path(protected, group, k)
        receipt = load(archived)
        source = case_path(parent, "Agent", k)
        if receipt["prefix"] != checksum(source) or receipt["contract"] != original_tag:
            raise ValueError("Stored release prefix differs.")
        dest = case_path(root, group, k)
        if collect and not dest.exists():
            if repo != active:
                slug = repo.replace("/", "_")
                store = data / "m2"
                snap = Snapshots(
                    store / (slug + ".git"),
                    load(store / "activity" / (slug + ".json"))["events"],
                    store / "trees" / slug,
                    None,
                )
                repository = Repository(None, snap, repo)
                active = repo
            box = Tools(repository, when)
            raw = at_deadline(load(source), 120)
            original_store = (
                data / "m3-retest"
                if group == "additional" and raw.get("reused_pilot")
                else parent
            ) / "replay"
            if receipt["old_m5_guard"]:
                raw = {
                    **raw,
                    "answer": conservative(),
                    "case_status": "archived_format_abstention",
                }
            remaining = max(
                0,
                120
                - (
                    raw["elapsed_seconds"]
                    if raw["elapsed_seconds"] is not None
                    else 120
                ),
            )
            if group == "additional":
                earlier = enhance(
                    raw,
                    original_store,
                    Replay(previous / "replay", "m5-files/" + original_tag + "/" + k),
                    box,
                    input_text(row),
                    n,
                    monotonic() + remaining,
                    rank_duplicates=False,
                )
                answer, ops = earlier["answer"], earlier.get("candidate_searches", [])
            else:
                baseline = load(case_path(previous, "cases", k))
                if baseline["baseline_sha256"] != checksum(source):
                    raise ValueError("Archived additional tool calls differ.")
                answer, ops = (
                    (baseline["answer"], baseline["searches"])
                    if group == "main"
                    else (baseline["file_answer"], baseline["file_searches"])
                )
            private = root / "replay"
            replay = Replay(private, "named/" + tag + "/" + k)
            remaining = max(
                0, remaining - sum(v["seconds"] for v in ops) - receipt["extra_seconds"]
            )
            answer, ops = released_answer(
                answer,
                ops,
                previous / "replay",
                protected,
                receipt,
                k,
                repo,
                when,
                private,
            )
            deployed = {**raw, "answer": answer, "candidate_searches": ops}
            job = {"repo": repo, "issue": n, "created": when}
            before = delivery(deployed, original_store, job, candidate_replay=private)
            t = monotonic()
            final = append_named(
                raw,
                deployed,
                box,
                input_text(row),
                replay,
                original_store,
                private,
                t + remaining,
            )
            seconds = monotonic() - t
            after = delivery(final, original_store, job, candidate_replay=private)
            old = before["answer"]["files"]
            new = after["answer"]["files"]
            if (
                new[: len(old)] != old
                or len(new) > len(old) + 1
                or len(new) > 5
                or any(
                    after["answer"][f] != before["answer"][f]
                    for f in answer
                    if f not in {"files", "evidence_refs"}
                )
                or not set(before["links"]) <= set(after["links"])
            ):
                raise ValueError("Named path changed earlier delivered evidence.")
            added = final.get("named_source_path")
            if bool(added) != (len(new) > len(old)) or (
                added
                and (
                    new[-1]["path"] != added
                    or not any(
                        "/blob/" in url and added + "#L" in url
                        for url in after["links"]
                    )
                )
            ):
                raise ValueError("The App did not expose the new source link.")
            write_json(
                dest,
                {
                    "id": k,
                    "contract": tag,
                    "release": checksum(archived),
                    "added": added,
                    "seconds": round(seconds, 5),
                },
            )
        saved = load(dest)
        if (
            saved["contract"] != tag
            or saved["release"] != checksum(archived)
            or saved["id"] != k
        ):
            raise ValueError("File comparison no longer matches the worker.")
        paths = set(gold[k]["files_gold"] or [])
        old = receipt["new"]
        added = saved["added"]
        was_hit = bool(paths.intersection(old))
        now_hit = was_hit or added in paths
        s = groups.setdefault(group, Counter())
        s.update(
            issues=1,
            scored=int(bool(paths)),
            old_paths=len(old),
            new_paths=len(old) + int(bool(added)),
            old_hits=int(was_hit),
            new_hits=int(now_hit),
            added=int(bool(added)),
            added_on_scored=int(bool(added and paths)),
            added_matches=int(added in paths),
            seconds=saved["seconds"],
        )
        if now_hit and not was_hit:
            changes.append(
                {
                    "id": k,
                    "group": group,
                    "path": added,
                    "repair_prs": gold[k]["repair_prs"],
                }
            )
    for s in groups.values():
        s["mean_seconds"] = round(s.pop("seconds") / s["issues"], 4)
    total = lambda key: sum(s[key] for s in groups.values())
    gates = {
        "at_least_two_new": len(changes) >= 2,
        "added_path_precision": total("added_on_scored") > 0
        and total("added_matches") >= 0.5 * total("added_on_scored"),
        "workload": total("added") <= 0.12 * total("issues"),
    }
    return {
        "contract": tag,
        "groups": groups,
        "gains": changes,
        "gates": gates,
        "development_passed": all(gates.values()),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["score", "verify"])
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    result = run(a.data, a.mode == "score")
    if a.mode == "score":
        write_json(a.report, result)
    elif result != load(a.report):
        raise ValueError("Named-file replay changed.")
    print("Named paths", result["groups"], result["gates"])
