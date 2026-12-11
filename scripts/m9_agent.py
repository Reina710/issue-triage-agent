"""Run the verified full Agent under both the project limit and a repository's daily limit."""

import json
import re
from collections import Counter
from threading import Event, Thread
from time import monotonic, time
from urllib.error import HTTPError
from urllib.parse import quote

from m2_snapshot import safe_path
from m2_tools import Tools
from m3_agent import Replay, Runner, conservative, evidence_from
from m3_bailian import BudgetLimit, charge, input_bound
from m8_data import input_text
from m9_history import repository
from m9_queue import claim, finish, policy, reserve, settle, timestamp, transaction
from model_identity import verify_model_window
from pilot_billing import measured_cny
from repair_backfill import backfill
from repair_history import RepairIndex
from study_engine import ROOT
from study_report import at_deadline, deadline
from study_transport import StudyBailian
from triage_candidates import enhance, verified_object


class GlobalLimit(Exception):
    pass


class DailyClient:
    def __init__(self, path, job, p, provider, clock=time):
        self.path, self.job, self.p, self.provider, self.clock = path, job, p, provider, clock

    def call(self, run, turn, payload, timeout):
        model = self.provider.model
        bound = charge(model, input_bound(payload), payload["max_tokens"])
        reserve(self.path, self.job, run, turn, self.clock(), bound, self.p["daily_cny"])
        try:
            res = self.provider.call(run, turn, payload, timeout)
        except BudgetLimit as e:
            settle(self.path, run, turn, 0)
            raise GlobalLimit from e
        except HTTPError as e:
            if e.code in {400, 401, 403, 404, 422, 429}:
                settle(self.path, run, turn, 0)
            raise
        usage = {
            "prompt_tokens": res["prompt_tokens"],
            "completion_tokens": res["completion_tokens"],
            "prompt_tokens_details": {"cached_tokens": res["cached_tokens"]},
        }
        settle(self.path, run, turn, float(measured_cny(usage, model)))
        return res


def earlier_issues(observations, job):
    for step, tool, data in observations:
        rows = data.get("hits", []) if tool == "search_issues" else [data]
        for rank, item in enumerate(rows, 1):
            issue = item.get("issue")
            try:
                created = timestamp(item.get("created_at"))
            except ValueError:
                continue
            if (
                type(issue) is not int
                or issue <= 0
                or issue == job["issue"]
                or item.get("ref") != f"issue#{issue}"
                or created >= job["created"]
            ):
                continue
            yield step, tool, rank, issue


def review_issue(observations, job):
    """First earlier issue the Agent read after finding it among a search's top five."""
    found = {}
    for step, tool, rank, issue in earlier_issues(observations, job):
        if tool == "search_issues" and rank <= 5:
            found.setdefault(issue, (step, rank))
        elif tool == "read_issue" and issue in found:
            search_step, search_rank = found[issue]
            if step > search_step:
                return {"issue": issue, "url": f"https://github.com/{job['repo']}/issues/{issue}",
                        "search_step": search_step, "rank": search_rank, "read_step": step}
    return None


def duplicate_evidence(answer, observations, job, links):
    """Describe only the historical search and read actions behind each delivered duplicate."""
    candidates = {row["issue"]: row["evidence"] for row in answer["duplicates"]}
    details = {}
    for _, tool, rank, issue in earlier_issues(observations, job):
        expected = f"https://github.com/{job['repo']}/issues/{issue}"
        if issue not in candidates or links.get(candidates[issue]) != expected:
            continue
        item = details.setdefault(issue, {"issue": issue, "url": expected, "best_rank": None, "read": False})
        if tool == "read_issue":
            item["read"] = True
        elif tool == "search_issues":
            item["best_rank"] = min(item["best_rank"] or rank, rank)
    return [details[n] for n in candidates if n in details]


def delivery(raw, replay, job, *, candidate_replay=None):
    guards = Counter()
    refs = {}
    steps = []
    observations = []
    lookups = []
    events = list(raw["trace"])
    if raw.get("candidate_searches"):
        events.append(
            {
                "step": 0,
                "decision": "local_candidate_search",
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "tools": raw["candidate_searches"],
            }
        )
    for e in events:
        local = e["decision"] == "local_candidate_search"
        step = {
            "step": e["step"],
            "decision": e["decision"],
            "tokens": e["prompt_tokens"] + e["completion_tokens"],
            "tools": [],
        }
        if e["decision"] == "unknown_tool":
            guards["unknown_tool"] += 1
        for a in e["tools"]:
            items = {"name": a["name"], "refs": a.get("refs", []), "error": a.get("error")}
            if a.get("error") in {"invalid_arguments", "unknown_tool", "time_scope_mismatch"}:
                guards[a["error"]] += 1
            step["tools"].append(items)
            h = a.get("result_sha256")
            if not h:
                continue
            store = candidate_replay if local and candidate_replay is not None else replay
            data = verified_object(store, h, job["repo"], job["created"])
            if not data.get("ok"):
                continue
            if not local and a["name"] in {"search_issues", "read_issue"}:
                items["result_sha256"] = h
                items["refs"] = list(evidence_from(data))
                observations.append((e["step"], a["name"], data["data"]))
            for ref, (issue, path) in evidence_from(data).items():
                base = "https://github.com/" + job["repo"]
                if issue is not None:
                    refs[ref] = f"{base}/issues/{issue}"
                elif path and safe_path(path):
                    lines = re.fullmatch(re.escape(path) + r":(\d+)-(\d+)", ref)
                    commit = data["data"].get("commit", "")
                    if lines and re.fullmatch(r"[0-9a-f]{40}", commit):
                        refs[ref] = f"{base}/blob/{commit}/{quote(path, safe='/')}#L{lines[1]}-L{lines[2]}"
        if local:
            lookups.extend(step["tools"])
        else:
            steps.append(step)
    guards["ungrounded"] = raw["ungrounded"]
    answer = raw["answer"]
    last = raw["trace"][-1] if raw["trace"] else {}
    review = None
    if (
        not answer["duplicates"]
        and not raw.get("case_status")
        and answer != conservative()
        and raw["elapsed_seconds"] is not None
        and raw["elapsed_seconds"] <= deadline()
        and last.get("decision") == "finalized"
        and last.get("forced_finish")
    ):
        review = review_issue(observations, job)
    return {
        "answer": answer,
        "duplicate_evidence": duplicate_evidence(answer, observations, job, refs),
        "review_issue": review,
        "steps": steps,
        "candidate_searches": lookups,
        "links": list(dict.fromkeys(refs[k] for k in answer["evidence_refs"] if k in refs)),
        "guards": dict(guards),
        "tokens": raw["tokens"],
        "budget_exhausted": raw["budget_exhausted"],
    }


def execute(dbfile, folder, ledger, encoder, api, job, p, secret, frozen=None):
    cfg = json.loads((ROOT / "configs/experiment.json").read_bytes())
    verify_model_window(cfg)
    if not (ledger / "bailian-identity.json").is_file() or not (ledger / "model-ledger.sqlite").is_file():
        raise ValueError("A project model identity and existing cumulative ledger are required.")
    repo = repository(folder, job["repo"], p, api, job["created"], encoder, frozen)
    client = StudyBailian(cfg, ledger, secret)
    try:
        replay = folder / "replay"
        runner = Runner(cfg["model"], DailyClient(dbfile, job, p, client), cfg["runner"], replay)
        run = f"m9/{job['repo_id']}/{job['id']}/{job['owner']}"
        box = Tools(repo, job["created"])
        initial = {"title": job["title"], "body": job["body"]}
        started = monotonic()
        seconds = cfg["runner"]["wall_seconds"]
        original = at_deadline(runner.run(run, box, initial), seconds)
        receipts = Replay(replay, run)
        deployed = enhance(
            original,
            replay,
            receipts,
            box,
            initial,
            job["issue"],
            started + seconds,
            rank_duplicates=False,
        )
        raw = backfill(original, deployed, box, input_text(initial), RepairIndex(repo.snapshots),
                       receipts, replay, replay, started + seconds)
        raw = at_deadline({**raw, "elapsed_seconds": monotonic() - started}, seconds)
        return delivery(raw, replay, job)
    finally:
        client.close()


def one(path, settings, analyze, clock=time):
    job = claim(path, settings, clock())
    if not job:
        return None
    stopped = Event()

    def heartbeat():
        while not stopped.wait(40):
            with transaction(path) as db:
                if not db.execute(
                    "UPDATE jobs SET until=? WHERE id=? AND owner=? AND state='running'",
                    (clock() + 180, job["id"], job["owner"]),
                ).rowcount:
                    return

    beat = Thread(target=heartbeat, daemon=True)
    beat.start()
    try:
        p = policy(settings, job["repo"])
        try:
            result = analyze(job, p)
        except Exception as e:  # noqa: BLE001 -- the persistent queue owns retries for a failed worker job
            finish(path, job, clock(), error=e, max_tries=p["attempts"])
        else:
            finish(path, job, clock(), result=result)
    finally:
        stopped.set()
        beat.join()
    return job["id"]
