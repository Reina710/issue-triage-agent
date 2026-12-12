"""Local, on-demand search for earlier reports. Suggestions are separate from the triage answer."""

import re
import subprocess
from collections import OrderedDict, defaultdict
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic

from history_routes import EarlierLinks, extract, ranked as rank_history
from explicit_source import mentions
from incident_preview import preview_ranking
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_snapshot import Snapshots
from m2_tools import canonical
from m3_agent import evidence_from
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m9_queue import REPO
from pair_encoder import ASSETS, REVISION, PairEncoder
from similar_rank import order, visible_candidates
from reported_source import source_link
from similar_reports import ReportIndex, rank_reports
from study_engine import ROOT
from triage_candidates import verified_object


def history_actions(result, replay, job, runs):
    """Older delivered traces identify tool results by their ordered references rather than digest."""
    calls = [
        a
        for step in result.get("steps", [])
        for a in step.get("tools", [])
        if a["name"] in {"search_issues", "read_issue"} and a.get("refs") and not a.get("error")
    ]
    old = defaultdict(list)
    if any(not a.get("result_sha256") for a in calls):
        for run in runs:
            folder = replay / "calls" / sha256(run.encode()).hexdigest()
            if not folder.is_dir():
                continue
            for ptr in sorted(folder.iterdir()):
                if not re.fullmatch(r"[0-9a-f]{64}", ptr.name):
                    continue
                obj = verified_object(replay, ptr.read_text("ascii"), job["repo"], job["created"])
                if not obj.get("ok"):
                    continue
                refs = tuple(evidence_from(obj))
                if refs and all(re.fullmatch(r"issue#[1-9]\d*", r) for r in refs):
                    kind = "search_issues" if "hits" in obj["data"] else "read_issue"
                    old[kind, refs].append(obj)
    actions = []
    for a in calls:
        if a.get("result_sha256"):
            obj = verified_object(replay, a["result_sha256"], job["repo"], job["created"])
        else:
            matches = old.get((a["name"], tuple(a["refs"])), [])
            if not matches:
                continue
            obj = matches[0]
        if not obj.get("ok") or list(evidence_from(obj)) != a["refs"]:
            raise ValueError("Historical issue references differ from their receipt.")
        actions.append((a["name"], obj["data"]))
    return actions


def public_rows(job, result, ranked):
    original = [v["issue"] for v in result["answer"]["duplicates"]]
    if result.get("review_issue"):
        original.append(result["review_issue"]["issue"])
    output = []
    for row in visible_candidates(original, ranked):
        n = row["issue"]
        if (
            type(n) is not int
            or n <= 0
            or n == job["issue"]
            or row["ref"] != f"issue#{n}"
            or row["created_at"] >= job["created"]
            or not REPO.fullmatch(job["repo"])
        ):
            raise ValueError("Similar issue lies outside the permitted history.")
        evidence = row.get("features", ())
        output.append(
            {
                "issue": n,
                "title": row["title"],
                "url": f"https://github.com/{job['repo']}/issues/{n}",
                "title_match": bool(row["title_rank"]),
                "body_match": bool(row.get("body_rank")),
                "read_in_agent": bool(row.get("read")),
                "shared_repro": bool(evidence and evidence[5]),
                "shared_symbol": bool(evidence and evidence[6]),
                **({"incident_comparison": row["incident_comparison"]} if "incident_comparison" in row else {}),
                **({k: bool(row[k]) for k in ("history_link", "mentioned", "semantic_scored")} if "depth" in row else {}),
            }
        )
    return output


class SimilarSearch:
    def __init__(self, folder, *, bge=None, frozen=None, settings=None, historical=None, incident_votes=None):
        self.folder = folder
        self.incident_votes = incident_votes
        self.bge, self.frozen = bge, frozen
        self.settings = settings if settings is not None else load(ROOT / "configs/similar-reports.json")
        self.ranking = {} if historical is False else load(ROOT / "configs/history-ranking.json")
        self.historical = bool(self.ranking.get("manual"))
        if self.historical and self.ranking["revision"] != REVISION:
            raise ValueError("The configured local reranker revision differs.")
        self.pair_signature = self.pair = self.graph = None
        self.guard = Lock()
        self.encoder = self.encoder_path = self.generation = self.history = self.body = None
        self.cache = OrderedDict()

    def sources(self, job, result):
        source_file = self.folder / "similar-sources.json"
        sources = load(source_file) if source_file.is_file() else {}
        if result.get("source") == "historical_rehearsal":
            folder = self.frozen or Path(sources.get("frozen") or self.folder.parent / "m2")
            if (
                job["repo"] not in self.settings["frozen_histories"]
                or job["created"] >= self.settings["dev_end"]
            ):
                raise ValueError("The archived corpus does not cover this development issue.")
        else:
            folder = self.folder / "history" / str(job["repo_id"])
            coverage = folder / (job["repo"].replace("/", "_") + ".coverage.json")
            if not coverage.is_file():
                raise FileNotFoundError("The repository's local issue history is unavailable.")
            cover = load(coverage)
            if cover["repository_id"] != job["repo_id"] or cover["as_of"] < job["created"]:
                raise ValueError("The repository's snapshot does not cover this issue.")
        bge = self.bge or Path(sources.get("bge") or self.folder.parent / "m2" / "bge")
        return folder / "histories" / (job["repo"].replace("/", "_") + ".jsonl"), bge

    def query(self, job, result, runs):
        if not self.settings["on_demand"] or not REPO.fullmatch(job["repo"]):
            return []
        if not self.guard.acquire(timeout=2):
            raise TimeoutError("Another historical query is loading.")
        try:
            return self._query(job, result, runs)
        finally:
            self.guard.release()

    def reported_source(self, job, result):
        repo = job["repo"]
        names = mentions(input_text(job), repo)
        files = [f["path"] for f in result.get("answer", {}).get("files", [])]
        if not names or len(files) >= 5 or not REPO.fullmatch(repo):
            return None
        try:
            path, _ = self.sources(job, result)
            folder = path.parent.parent
            slug = repo.replace("/", "_")
            events = load(folder / "activity" / (slug + ".json"))["events"]
            snapshot = Snapshots(folder / (slug + ".git"), events, folder / "trees" / slug, None)
            return source_link(snapshot, repo, job["created"], names, files, monotonic() + 4)
        except (LookupError, OSError, UnicodeError, ValueError, subprocess.SubprocessError):
            return None

    def _query(self, job, result, runs):
        path, bge = self.sources(job, result)
        stat = path.stat()
        model_folder = bge.parent / "issue-reranker"
        pair_signature = None
        if self.historical and self.settings["on_demand"] == "pairwise":
            artifacts = [model_folder / Path(name).name for name in ASSETS]
            if all(file.is_file() for file in artifacts):
                pair_signature = (str(model_folder.resolve()), tuple((s.st_ino, s.st_size, s.st_mtime_ns) for s in (file.stat() for file in artifacts)))
        generation = (
            job["repo"],
            str(path.resolve()),
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            str(bge.resolve()),
            pair_signature,
        )
        deadline = monotonic() + 90
        method = self.settings["on_demand"]
        if generation != self.generation:
            if (
                result.get("source") == "historical_rehearsal"
                and checksum(path) != self.settings["frozen_histories"][job["repo"]]
            ):
                raise ValueError("The archived repository history differs from its published freeze.")
            self.cache.clear()
            self.history = self.body = self.generation = self.graph = None
            if self.pair_signature != pair_signature:
                self.pair = PairEncoder(model_folder) if pair_signature else None
                self.pair_signature = pair_signature
            if self.encoder_path != bge.resolve():
                if self.encoder:
                    self.encoder.close()
                self.encoder = self.encoder_path = None
                self.encoder = Encoder(bge)
                self.encoder_path = bge.resolve()
            rows = read_rows(path)
            self.history = IssueIndex(rows, self.encoder)
            if method != "title":
                self.body = ReportIndex(self.history.rows, deadline)
            if self.pair is not None:
                self.graph = EarlierLinks(self.history.rows, job["repo"])
            endstat = path.stat()
            if (stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
                endstat.st_ino,
                endstat.st_size,
                endstat.st_mtime_ns,
            ):
                raise ValueError("The snapshot was replaced during the query.")
            self.generation = generation
        key = (job["id"], job["content"], sha256(canonical(result)).hexdigest())
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        initial = input_text(job)
        if method == "title":
            from m4_baselines import search_query

            found = self.history.search(
                search_query(initial["title"], initial["body"]), job["created"], 10, None, deadline
            )
            ranked = [{**v, "title_rank": i} for i, v in enumerate(found, 1)]
        else:
            actions = history_actions(result, self.folder / "replay", job, runs)
            found = rank_reports(
                self.body,
                self.history,
                job["repo"],
                job["issue"],
                job["created"],
                initial,
                actions,
                deadline,
            )
            if self.graph is not None:
                enriched = extract(self.history, self.graph, self.pair, job["issue"], job["created"],
                                   initial, found, self.settings["weights"], deadline)
                ranked = rank_history(enriched, self.ranking["weights"])
                ranked = preview_ranking(job, result, ranked, self.incident_votes)
            else:
                ranked = order(found, method, self.settings["weights"])
        visible = public_rows(job, result, ranked)
        self.cache[key] = visible
        if len(self.cache) > 200:
            self.cache.popitem(last=False)
        return visible

    def close(self):
        with self.guard:
            self.cache.clear()
            self.body = self.history = self.generation = self.encoder_path = None
            self.pair = self.pair_signature = self.graph = None
            if self.encoder:
                self.encoder.close()
                self.encoder = None
