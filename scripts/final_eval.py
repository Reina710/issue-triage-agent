"""Open registered holdouts once, build their time views, run and record the four methods."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event

from heldout_protocol import (
    log_event,
    mask_row,
    open_session,
    task_sets,
    validate_prereg,
    session_guard,
    verify_membership,
    bind_dataset,
)
from m1_github import BRANCH_TIP, GitHub, write_json
from m1_probe import load
from m2_collect import DETAILS, IDS, branch_activity, build, history
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_snapshot import Snapshots
from m2_tools import Repository
from study_transport import StudyBailian
from study_io import stable_io
from github_transport import history_open
from m3_pilot import checksum
from study_engine import MAIN, ROOT, StudyClient, run_jobs, study_lock


def extend_main(github, repo, start, end, seed, destination):
    ids = []
    owner, name = repo.split("/")
    after = None
    while True:
        page = github.graphql(
            IDS.replace("direction:ASC", "direction:DESC"), owner=owner, repo=name, after=after
        )["repository"]["issues"]
        ids.extend(n["id"] for n in page["nodes"] if start <= n["createdAt"] < end)
        if not page["pageInfo"]["hasNextPage"] or page["nodes"][-1]["createdAt"] < start:
            break
        after = page["pageInfo"]["endCursor"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(".partial")
    with seed.open("rb") as original, tmp.open("wb") as output:
        shutil.copyfileobj(original, output)
        for offset in range(0, len(ids), 40):
            sub = ids[offset : offset + 40]
            nodes = github.graphql(DETAILS, ids=sub)["nodes"]
            for expected, node in zip(sub, nodes, strict=True):
                if not node or expected != node["id"] or not start <= node["createdAt"] < end:
                    raise ValueError("An evaluation-time history entry changed.")
                output.write(
                    (
                        json.dumps(history(github, node), ensure_ascii=False, separators=(",", ":")) + "\n"
                    ).encode()
                )
    tmp.replace(destination)


def data_for(repo, folder, m1, m2, config, github):
    slug = repo.replace("/", "_")
    main = repo in config["repositories"]["main"]
    first = config["data"]["heldout_from"]
    end = config["data"]["freeze_at"]
    dest = folder / "histories" / f"{slug}.jsonl"
    if not dest.exists():
        if main:
            extend_main(github, repo, first, end, m2 / "histories" / f"{slug}.jsonl", dest)
        else:
            build(github, repo, end, folder)
    activity = folder / "activity" / f"{slug}.json"
    if main:
        branch = load(m1 / "commits" / f"{slug}.json")["branch"]
        git_dir = m2 / f"{slug}.git"
    else:
        owner, name = repo.split("/")
        branch = github.graphql(BRANCH_TIP, owner=owner, name=name)["repository"]["defaultBranchRef"]["name"]
        git_dir = folder / f"{slug}.git"
        if not git_dir.exists():
            cmd = ["git"]
            if os.environ.get("IA_PUBLIC_GIT_DIRECT") == "1":
                cmd += ["-c", "http.proxy="]
            subprocess.run(
                [
                    *cmd,
                    "clone",
                    "--bare",
                    "--single-branch",
                    "--no-tags",
                    "--branch",
                    branch,
                    f"https://github.com/{repo}.git",
                    str(git_dir),
                ],
                check=True,
                timeout=600,
            )
    if not activity.exists():
        write_json(activity, {"branch": branch, "events": branch_activity(github, repo, branch, first)})
    return dest, activity, git_dir


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("m1-dir", "m2-dir", "study-dir"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--resume-reason")
    a = p.parse_args()
    folder = a.study_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        p.error("Keep private evaluation inputs and traces outside the published tree.")
    secret = os.environ.get("DASHSCOPE_API_KEY")
    if not (secret and (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))):
        p.error("Set the read-only GitHub and Beijing inference credentials before opening.")
    prereg, digest = validate_prereg(a.m1_dir)
    with session_guard(folder), stable_io():
        evaluate(a, folder, secret, prereg, digest)


def evaluate(a, folder, secret, prereg, digest):
    config = load(ROOT / "configs/experiment.json")
    for repo, expected in prereg["seed_history_sha256"].items():
        if checksum(a.m2_dir / "histories" / (repo.replace("/", "_") + ".jsonl")) != expected:
            raise ValueError("Development history seed differs from the committed holdout protocol.")
    bind_dataset(a.m1_dir, folder, prereg["manifests"], digest)
    session = open_session(folder, digest, a.resume_reason)
    time_groups = load(a.m1_dir / "manifests/heldout_time.json")
    cross = config["repositories"]["heldout_repo"]
    groups = {**time_groups, cross: load(a.m1_dir / "manifests/heldout_repo.json")}
    verify_membership(
        groups, load(a.m1_dir / "manifests/time_probe.json"), load(a.m1_dir / "manifests/dev.json")
    )
    github = GitHub(folder / "data/github", open_request=history_open())
    encoder = Encoder(a.m2_dir / "bge")
    model = StudyBailian(config, a.m1_dir, secret)
    stop = Event()
    client = StudyClient(model, stop)
    maps = load(ROOT / "configs/label_map/selected.json")["repositories"]
    included = {}
    attrition = {}
    gold = {}
    try:
        for repo, tasks in groups.items():
            allowed = task_sets(tasks)
            ids = sorted(set().union(*allowed.values()))
            if not ids:
                included[repo] = []
                continue
            dest, activity, git_dir = data_for(repo, folder / "data", a.m1_dir, a.m2_dir, config, github)
            slug = repo.replace("/", "_")
            contract = {
                "preregistration": digest,
                "session": session["session"],
                "repo": repo,
                "history": checksum(dest),
                "branch_activity": checksum(activity),
            }
            namespace = study_lock(folder / "protocols" / slug, contract)
            with dest.open(encoding="utf8") as stream:
                idx = IssueIndex([json.loads(line) for line in stream], encoder)
            branch = load(activity)
            store = Snapshots(git_dir, branch["events"], folder / "trees" / slug, encoder)
            repository = Repository(idx, store, repo)
            # Only the scorer uses these derived labels, canonical IDs and repair paths.
            records = {r["number"]: r for r in load(a.m1_dir / "records" / f"{slug}.json")}
            jobs = []
            included[repo] = []
            for key in ids:
                number = int(key.split("#")[1])
                row = idx.rows.get(number)
                if (
                    not row
                    or not row["titles"]
                    or row["created"] != row["body_since"]
                    or row["titles"][0][0] != row["created"]
                ):
                    attrition[key] = "Initial issue text cannot be established at the frozen issue time."
                    continue
                as_of = row["created"]
                initial = {"title": row["titles"][0][1], "body": row["body"]}
                if as_of != records[number]["created_at"]:
                    raise ValueError("Holdout issue identity or initial title changed.")
                included[repo].append(key)
                gold[key] = mask_row(key, records[number], allowed)
                jobs.extend(
                    (
                        folder / "runs",
                        namespace,
                        method,
                        key,
                        initial,
                        repository,
                        as_of,
                        config,
                        client,
                        maps[repo],
                        None,
                    )
                    for method in MAIN
                )
            log_event(
                folder,
                {
                    **session,
                    "event": "repository_run",
                    "repository": repo,
                    "planned_unique": len(ids),
                    "eligible_unique": len(included[repo]),
                },
            )
            run_jobs(jobs, a.workers, stop)
        from m6_report import report
        from verify_study import verify_runs

        ids = [key for group in included.values() for key in group]
        check = verify_runs(folder / "runs", {m: ids for m in MAIN}, gold, a.m1_dir, config)
        report(folder, a.m1_dir, included, attrition, gold, prereg, check)
        log_event(folder, {**session, "event": "complete", "scored_unique": sum(map(len, included.values()))})
        write_json(folder / "completed.json", {"session": session["session"], "prereg": digest})
        (ROOT / "docs/heldout_log.jsonl").write_bytes((folder / "heldout_log.jsonl").read_bytes())
    except BaseException as error:
        log_event(folder, {**session, "event": "interrupted", "error_class": type(error).__name__})
        raise
    finally:
        model.close()
        encoder.close()


if __name__ == "__main__":
    main()
