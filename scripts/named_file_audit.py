"""Verify caller-named paths on previously unused reports with public merged-fix evidence."""

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic

from automatic_history import closed, registered_ids
from duplicate_pair_study import group_data
from explicit_source import mentions, resolve_paths
from github_transport import history_open
from m1_github import TIMELINE, TIMELINE_TYPES, GitHub, write_json
from m1_gold import is_source, merged_repairs
from m1_probe import load
from m2_collect import branch_activity
from m2_snapshot import Snapshots
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import input_text, read_rows
from study_engine import ROOT


START = "2024-01-01T00:00:00Z"


def prepare(data, api):
    work = data / "named-file/independent"
    config = load(ROOT / "configs/similar-reports.json")
    end = config["dev_end"]
    cases, _, _ = group_data(data, True)
    excluded = registered_ids(data) | set(cases)
    excluded.update(
        k.split("#")[0] + "#" + str(v["gold"]) for k, v in cases.items() if v["gold"]
    )
    totals, predictions = {}, []
    for repo, source_hash in config["frozen_histories"].items():
        slug = repo.replace("/", "_")
        history = data / "m2/histories" / (slug + ".jsonl")
        if checksum(history) != source_hash:
            raise ValueError("Frozen issue archive differs.")
        activity = work / "activity" / (slug + ".json")
        if not activity.exists():
            branch = load(data / "m2/activity" / (slug + ".json"))["branch"]
            events = branch_activity(api, repo, branch, START)
            write_json(activity, {"repo": repo, "branch": branch, "events": events})
        snap = Snapshots(
            data / "m2" / (slug + ".git"),
            load(activity)["events"],
            work / "trees" / slug,
            None,
        )
        rows = []
        for row in read_rows(history):
            key = f"{repo}#{row['number']}"
            if (
                key in excluded
                or not START <= row["created"] < end
                or not closed(row, end)
            ):
                continue
            names = mentions(
                input_text({"title": row["titles"][0][1], "body": row["body"]}), repo
            )
            if names:
                rows.append((key, row["created"], names))
        rows.sort(key=lambda r: sha256(("named-file/fresh/" + r[0]).encode()).digest())
        stats = Counter(
            eligible=len(rows), sampled=min(len(rows), 160), no_snapshot=0, resolved=0
        )
        for key, when, names in rows[:160]:
            try:
                rev = snap.revision(when)
            except LookupError:
                stats["no_snapshot"] += 1
                continue
            end_read = monotonic() + 25
            picks = resolve_paths(
                names, (p for p, _, _ in snap.entries(rev["commit"], end_read))
            )
            if not picks:
                continue
            src = snap.read_file(rev, picks[0], 1, 3, end_read)
            if src["path"] != picks[0] or src["commit"] != rev["commit"]:
                raise ValueError("Independent source proof differs.")
            predictions.append(
                {
                    "id": key,
                    "created": when,
                    "path": picks[0],
                    "commit": rev["commit"],
                    "ref": src["ref"],
                    "read_sha256": sha256(canonical(src)).hexdigest(),
                }
            )
            stats["resolved"] += 1
        totals[repo] = stats
        print(repo, dict(stats), flush=True)
    return {
        "protocol": checksum(ROOT / "docs/named-file-method.md"),
        "selection": totals,
        "until": end,
        "predictions": predictions,
        "predictions_sha256": sha256(canonical(predictions)).hexdigest(),
    }


def repairs(trial, api):
    end = trial["until"]
    rows = []
    for repo in trial["selection"]:
        owner, name = repo.split("/")
        samples = [r for r in trial["predictions"] if r["id"].split("#")[0] == repo]
        for start in range(0, len(samples), 15):
            batch = samples[start : start + 15]
            aliases = " ".join(
                f"i{n}:issue(number:{n}){{id number state createdAt closedAt lastEditedAt "
                f"timelineItems(first:35,itemTypes:[{TIMELINE_TYPES}]){{{TIMELINE}}}}}"
                for n in [int(r["id"].split("#")[1]) for r in batch]
            )
            query = (
                "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
                + aliases
                + "}}"
            )
            items = api.graphql(query, owner=owner, name=name)["repository"]
            for row in batch:
                n = int(row["id"].split("#")[1])
                obj = items[f"i{n}"]
                if not obj or obj["number"] != n or obj["createdAt"] != row["created"]:
                    raise ValueError("Historical issue identity differs.")
                if (
                    obj["state"] != "CLOSED"
                    or obj["lastEditedAt"]
                    or not obj["closedAt"]
                    or obj["closedAt"] >= end
                ):
                    continue
                events = [
                    e
                    for e in api.complete(obj, "timelineItems")
                    if e and e["createdAt"] < end
                ]
                closings = [e for e in events if e["__typename"] == "ClosedEvent"]
                if (
                    not closings
                    or abs(
                        (
                            datetime.fromisoformat(closings[-1]["createdAt"])
                            - datetime.fromisoformat(obj["closedAt"])
                        ).total_seconds()
                    )
                    > 2
                ):
                    continue
                pulls = merged_repairs(
                    events, {"created_at": row["created"], "repo": repo}, end
                )
                files = {
                    p: [
                        f["filename"]
                        for f in api.pr_files(repo, p)
                        if is_source(f["filename"])
                    ]
                    for p in pulls
                }
                if not any(files.values()):
                    continue
                rows.append(
                    {
                        **row,
                        "pulls": [
                            {"pr": p, "event": e, "source_paths": files[p]}
                            for p, e in sorted(pulls.items())
                        ],
                        "hit": any(row["path"] in v for v in files.values()),
                    }
                )
        print(
            repo,
            "merged repairs checked",
            sum(r["id"].startswith(repo + "#") for r in rows),
            flush=True,
        )
    return rows


def report(trial, rows):
    if (
        trial["protocol"] != checksum(ROOT / "docs/named-file-method.md")
        or trial["predictions_sha256"]
        != sha256(canonical(trial["predictions"])).hexdigest()
    ):
        raise ValueError("The pre-scoring predictions differ.")
    inputs = {r["id"]: r for r in trial["predictions"]}
    for r in rows:
        if any(r[k] != v for k, v in inputs[r["id"]].items()) or r["hit"] != any(
            r["path"] in p["source_paths"] for p in r["pulls"]
        ):
            raise ValueError("Independent repair provenance differs.")
    hits = sum(r["hit"] for r in rows)
    return {
        "selection": trial["selection"],
        "predictions_sha256": trial["predictions_sha256"],
        "scored": len(rows),
        "hits": hits,
        "passed": len(rows) >= 10 and hits >= 0.6 * len(rows),
        "cases": rows,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["prepare", "score", "verify"])
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    work = a.data / "named-file/independent"
    if a.mode == "prepare":
        api = GitHub(work / "github", history_open())
        trial = prepare(a.data, api)
        dest = work / "predictions.json"
        if dest.exists() and load(dest) != trial:
            raise ValueError("Previously recorded path predictions would change.")
        write_json(dest, trial)
    else:
        if not a.report:
            p.error("--report required")
        trial = load(work / "predictions.json")
        labels = work / "verified-prs.json"
        if a.mode == "score" and not labels.exists():
            write_json(labels, repairs(trial, GitHub(work / "github", history_open())))
        result = report(trial, load(labels))
        if a.mode == "score":
            write_json(a.report, result)
        elif result != load(a.report):
            raise ValueError("Independent file report differs.")
        print(
            "Independent paths",
            result["hits"],
            result["scored"],
            "Pass",
            result["passed"],
        )
