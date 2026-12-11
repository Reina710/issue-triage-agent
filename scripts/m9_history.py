"""Build as-of histories for explicitly enrolled public repositories without touching research archives."""

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from m1_github import write_json
from m2_collect import branch_activity, build
from m2_tools import Repository
from m9_github import API


class HistoryAPI:
    def __init__(self, api, policy):
        self.api, self.policy = api, policy

    def request(self, url, body=None):
        method = "POST" if body else "GET"
        return self.api.fetch(url, method, self.api.token(self.policy), body)

    def graphql(self, query, **variables):
        res = self.request(API + "/graphql", {"query": query, "variables": variables})["value"]
        if res.get("errors"):
            raise ValueError("GitHub history query failed.")
        return res["data"]


def sync(folder, repo, p, api, when):
    slug = repo.replace("/", "_")
    live = api.call(p, "/repos/" + repo)
    if (
        live.get("private") is not False
        or live["id"] != p["repository_id"]
        or live["full_name"].lower() != repo
    ):
        raise ValueError("Only the enrolled public repository can be indexed.")
    now = datetime.now(UTC).replace(microsecond=0)
    cutoff = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if cutoff < when:
        raise ValueError("Future issue timestamp.")
    mirror = folder / (slug + ".git")
    folder.mkdir(parents=True, exist_ok=True)
    if not mirror.exists():
        subprocess.run(["git", "init", "--bare", str(mirror)], capture_output=True, check=True, timeout=30)
    # Only the configured public GitHub slug selects the origin. Fetch blobs without a checkout.
    subprocess.run(
        [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "protocol.file.allow=never",
            "--git-dir",
            str(mirror),
            "fetch",
            "--no-tags",
            "--",
            f"https://github.com/{repo}.git",
            "+refs/heads/*:refs/heads/*",
        ],
        check=True,
        capture_output=True,
        timeout=240,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    history = HistoryAPI(api, p)
    begin = (datetime.fromisoformat(when) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = branch_activity(history, repo, live["default_branch"], begin)
    with TemporaryDirectory(dir=folder) as temp:
        tmp = Path(temp)
        build(history, repo, cutoff, tmp)
        (folder / "histories").mkdir(exist_ok=True)
        (folder / "activity").mkdir(exist_ok=True)
        write_json(tmp / "activity.json", {"branch": live["default_branch"], "events": events})
        (folder / (slug + ".coverage.json")).unlink(missing_ok=True)
        (tmp / "histories" / (slug + ".jsonl")).replace(folder / "histories" / (slug + ".jsonl"))
        (tmp / "activity.json").replace(folder / "activity" / (slug + ".json"))
        write_json(
            tmp / "coverage.json", {"as_of": cutoff, "start": when, "repository_id": p["repository_id"]}
        )
        (tmp / "coverage.json").replace(folder / (slug + ".coverage.json"))


def repository(data, repo, p, api, when, encoder, frozen=None):
    if frozen:
        from study_engine import ROOT

        cfg = json.loads((ROOT / "configs/experiment.json").read_bytes())
        if repo not in cfg["repositories"]["main"] or when >= cfg["data"]["heldout_from"]:
            raise ValueError("Frozen M2 inputs do not cover this repository and creation time.")
        return Repository.load(frozen, repo, encoder)
    repo_dir = data / "history" / str(p["repository_id"])
    coverage = repo_dir / (repo.replace("/", "_") + ".coverage.json")
    repo_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(repo_dir / "history.lock.sqlite", timeout=300)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        seen = json.loads(coverage.read_bytes()) if coverage.is_file() else {}
        if seen.get("repository_id") != p["repository_id"] or not seen.get("start", "~") <= when <= seen.get(
            "as_of", ""
        ):
            sync(repo_dir, repo, p, api, when)
        return Repository.load(repo_dir, repo, encoder)
