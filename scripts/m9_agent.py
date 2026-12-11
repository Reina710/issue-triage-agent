"""Run the verified full Agent under both the project limit and a repository's daily limit."""

import json
import re
from collections import Counter
from hashlib import sha256
from threading import Event, Thread
from time import time
from urllib.error import HTTPError
from urllib.parse import quote

from m2_snapshot import safe_path
from m2_tools import Tools
from m3_agent import Runner, conservative, evidence_from
from m3_bailian import BudgetLimit, charge, input_bound
from m9_history import repository
from m9_queue import claim, finish, policy, reserve, settle, timestamp, transaction
from model_identity import verify_model_window
from pilot_billing import measured_cny
from study_engine import ROOT
from study_report import deadline
from study_transport import StudyBailian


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


def review_issue(observations, job):
    """First earlier issue the Agent read after finding it among a search's top five."""
    found = {}
    for step, tool, data in observations:
        rows = data.get("hits", [])[:5] if tool == "search_issues" else [data]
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
            if tool == "search_issues":
                found.setdefault(issue, (step, rank))
            elif tool == "read_issue" and issue in found:
                search_step, search_rank = found[issue]
                if step <= search_step:
                    continue
                return {
                    "issue": issue,
                    "url": f"https://github.com/{job['repo']}/issues/{issue}",
                    "search_step": search_step,
                    "rank": search_rank,
                    "read_step": step,
                }
    return None


def delivery(raw, replay, job):
    guards = Counter()
    refs = {}
    steps = []
    observations = []
    for e in raw["trace"]:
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
            if not re.fullmatch("[0-9a-f]{64}", h):
                raise ValueError("Invalid evidence identifier.")
            b = (replay / "objects" / h).read_bytes()
            if sha256(b).hexdigest() != h:
                raise ValueError("Evidence object differs.")
            data = json.loads(b)
            if not data.get("ok"):
                continue
            if (data["repo"], data["as_of"]) != (job["repo"], job["created"]):
                raise ValueError("Evidence scope differs.")
            if a["name"] in {"search_issues", "read_issue"}:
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
        "review_issue": review,
        "steps": steps,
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
        raw = runner.run(run, Tools(repo, job["created"]), {"title": job["title"], "body": job["body"]})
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
