"""Durable delivery deduplication, issue revisions, per-repository quotas and worker leases."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from math import ceil, isfinite
from uuid import uuid4

from m2_search import redact
from m2_tools import canonical
from m3_agent import LABELS

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
NANO = 1_000_000_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (guid TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
 id INTEGER PRIMARY KEY, repo TEXT NOT NULL, repo_id INTEGER NOT NULL, installation INTEGER NOT NULL,
 issue INTEGER NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, content TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, intake_mode TEXT NOT NULL, state TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
 due REAL NOT NULL, owner TEXT, until REAL, result TEXT, reason TEXT,
 UNIQUE(repo_id, issue, updated, content));
CREATE INDEX IF NOT EXISTS ready ON jobs(state,due);
CREATE INDEX IF NOT EXISTS revisions ON jobs(repo_id,issue,updated,id);
CREATE TABLE IF NOT EXISTS dead_letters(job INTEGER PRIMARY KEY, failed REAL NOT NULL,
 attempts INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS starts(repo_id INTEGER, at REAL);
CREATE INDEX IF NOT EXISTS starts_repo ON starts(repo_id,at);
CREATE TABLE IF NOT EXISTS fees (
 run TEXT, turn INTEGER, repo_id INTEGER NOT NULL, job INTEGER NOT NULL, day TEXT NOT NULL,
 ceiling INTEGER NOT NULL, actual INTEGER, PRIMARY KEY(run,turn));
CREATE TABLE IF NOT EXISTS publications (
 job INTEGER PRIMARY KEY, mode TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
 started REAL NOT NULL, remote_id INTEGER, label TEXT, label_applied INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS reactions (job INTEGER, user INTEGER, vote TEXT, PRIMARY KEY(job,user,vote));
CREATE TABLE IF NOT EXISTS label_feedback (job INTEGER, action TEXT, PRIMARY KEY(job,action));
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at REAL, repo TEXT, job INTEGER, kind TEXT, n INTEGER);
CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT);
"""


class DailyLimit(Exception):
    pass


def date_key(now):
    return datetime.fromtimestamp(now, UTC).date().isoformat()


def number(v):
    if type(v) is not int or v <= 0 or v > 2**63 - 1:
        raise ValueError("Expected a positive GitHub ID.")
    return v


def timestamp(s):
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", s):
        raise ValueError("Expected a GitHub UTC timestamp.")
    datetime.fromisoformat(s)
    return s


def policy(settings, repo):
    if not REPO.fullmatch(repo) or repo != repo.lower():
        raise ValueError("Invalid configured repository.")
    p = settings["repositories"][repo]
    m = p.get("mode", "dry_run")
    if m not in {"dry_run", "comment", "label"}:
        raise ValueError("Invalid output mode.")
    number(p["repository_id"])
    number(p["installation_id"])
    maintainers = p.get("maintainers", [])
    if not isinstance(maintainers, list) or any(not number(i) for i in maintainers):
        raise ValueError("Invalid maintainers.")
    if m != "dry_run" and not (isinstance(p.get("consent"), str) and p["consent"].strip() and maintainers):
        raise ValueError("Write modes require the repository's recorded consent and maintainers.")
    if m == "comment":
        number(p["bot_user_id"])
    labels = p.get("labels", {})
    if (
        (m == "label" and not labels)
        or not isinstance(labels, dict)
        or any(
            k not in LABELS
            or not isinstance(v, str)
            or not v.strip()
            or len(v) > 50
            or any(ord(c) < 32 for c in v)
            for k, v in labels.items()
        )
    ):
        raise ValueError("Invalid repository label mapping.")
    quota = {k: p.get(k, settings[k]) for k in ("hourly_jobs", "daily_cny", "attempts")}
    if any(type(quota[k]) is not int or quota[k] < 1 for k in ("hourly_jobs", "attempts")):
        raise ValueError("Invalid repository queue quota.")
    if (
        type(quota["daily_cny"]) not in (int, float)
        or not isfinite(quota["daily_cny"])
        or quota["daily_cny"] <= 0
    ):
        raise ValueError("Invalid daily cost cap.")
    return {**p, **quota, "mode": m, "maintainers": maintainers, "labels": labels}


def init(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def log(db, now, repo, job, kind, n=1):
    db.execute("INSERT INTO audit(at,repo,job,kind,n) VALUES(?,?,?,?,?)", (now, repo, job, kind, n))


def latest(db, rid, issue):
    return db.execute(
        "SELECT * FROM jobs WHERE repo_id=? AND issue=? ORDER BY updated DESC,id DESC LIMIT 1", (rid, issue)
    ).fetchone()


def receive(path, settings, guid, event, payload, raw, now):
    if event == "ping":
        return "pong"
    if event != "issues" or payload.get("action") not in {"opened", "edited", "labeled", "unlabeled"}:
        return "ignored"
    obj = payload["repository"]
    repo = obj["full_name"].lower()
    if repo not in settings["repositories"] or obj.get("private") is not False:
        return "ignored"
    p = policy(settings, repo)
    rid, inst = number(obj["id"]), number(payload["installation"]["id"])
    if (rid, inst) != (p["repository_id"], p["installation_id"]):
        return "ignored"
    obj = payload["issue"]
    issue, action = number(obj["number"]), payload["action"]
    if "pull_request" in obj:
        return "ignored"
    with transaction(path) as db:
        fingerprint = sha256(raw).hexdigest()
        prior = db.execute("SELECT content FROM deliveries WHERE guid=?", (guid,)).fetchone()
        if prior:
            if prior[0] != fingerprint:
                raise ValueError("Conflicting delivery ID.")
            return "duplicate"
        db.execute("INSERT INTO deliveries VALUES(?,?)", (guid, fingerprint))
        if action in {"labeled", "unlabeled"}:
            actor = number(payload["sender"]["id"])
            if actor not in p["maintainers"] or payload["sender"].get("type") == "Bot":
                return "ignored"
            label = payload["label"]["name"]
            job = db.execute(
                "SELECT j.id,p.mode,p.label_applied FROM publications p JOIN jobs j ON j.id=p.job WHERE j.repo_id=? AND j.issue=? AND p.label=? AND p.state='sent' AND p.started<? ORDER BY p.started DESC LIMIT 1",
                (rid, issue, label, datetime.fromisoformat(timestamp(obj["updated_at"])).timestamp() + 1),
            ).fetchone()
            if job and (action == "labeled" or job["label_applied"]):
                db.execute("INSERT OR IGNORE INTO label_feedback VALUES(?,?)", (job["id"], action))
            return "feedback"
        created, updated = timestamp(obj["created_at"]), timestamp(obj["updated_at"])
        if (
            updated < created
            or not isinstance(obj["title"], str)
            or (obj.get("body") is not None and not isinstance(obj["body"], str))
        ):
            raise ValueError("Invalid issue data.")
        title, body = redact(obj["title"][:500]), redact((obj.get("body") or "")[:3600])
        content = sha256(canonical([obj["title"], obj.get("body") or ""])).hexdigest()
        old = latest(db, rid, issue)
        if old and updated < old["updated"]:
            return "unchanged"
        if old and old["content"] == content:
            if updated > old["updated"]:
                db.execute("UPDATE jobs SET updated=? WHERE id=?", (updated, old["id"]))
            return "unchanged"
        known = db.execute(
            "SELECT 1 FROM jobs WHERE repo_id=? AND issue=? AND updated=? AND content=?",
            (rid, issue, updated, content),
        ).fetchone()
        if known:
            return "duplicate"
        db.execute(
            "UPDATE jobs SET state='superseded' WHERE repo_id=? AND issue=? AND state='queued'", (rid, issue)
        )
        db.execute(
            "INSERT INTO jobs(repo,repo_id,installation,issue,created,updated,content,title,body,intake_mode,state,due) VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?)",
            (repo, rid, inst, issue, created, updated, content, title, body, p["mode"], now),
        )
        return "queued"


def claim(path, settings, now):
    with transaction(path) as db:
        if db.execute("SELECT 1 FROM control").fetchone():
            return None
        db.execute("DELETE FROM starts WHERE at<=?", (now - 3600,))
        for r in db.execute(
            "SELECT * FROM jobs WHERE (state='queued' AND due<=?) OR (state='running' AND until<=?) ORDER BY due,id",
            (now, now),
        ).fetchall():
            rid = r["repo_id"]
            if latest(db, rid, r["issue"])["id"] != r["id"]:
                db.execute("UPDATE jobs SET state='superseded',owner=NULL WHERE id=?", (r["id"],))
                continue
            if r["repo"] not in settings["repositories"]:
                db.execute("UPDATE jobs SET state='disabled',owner=NULL WHERE id=?", (r["id"],))
                continue
            p = policy(settings, r["repo"])
            if (p["repository_id"], p["installation_id"]) != (rid, r["installation"]):
                db.execute("UPDATE jobs SET state='disabled',owner=NULL WHERE id=?", (r["id"],))
                continue
            if r["tries"] >= p["attempts"]:
                db.execute("UPDATE jobs SET state='dead',reason='attempts',owner=NULL WHERE id=?", (r["id"],))
                db.execute(
                    "INSERT OR REPLACE INTO dead_letters VALUES(?,?,?,?)",
                    (r["id"], now, r["tries"], "lease_expired"),
                )
                continue
            if (
                db.execute("SELECT count(*) FROM starts WHERE repo_id=?", (rid,)).fetchone()[0]
                >= p["hourly_jobs"]
            ):
                continue
            owner = uuid4().hex
            db.execute("INSERT INTO starts VALUES(?,?)", (rid, now))
            db.execute(
                "UPDATE jobs SET state='running',tries=tries+1,until=?,owner=? WHERE id=?",
                (now + 180, owner, r["id"]),
            )
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (r["id"],)).fetchone())
    return None


def finish(path, job, now, *, result=None, error=None, max_tries=4):
    with transaction(path) as db:
        row = db.execute(
            "SELECT * FROM jobs WHERE id=? AND state='running' AND owner=?", (job["id"], job["owner"])
        ).fetchone()
        if not row:
            return
        state, reason, due = "done", None, now
        if error:
            reason = type(error).__name__
            if reason in {"ModelChanged", "ReconciliationRequired", "GlobalLimit"}:
                db.execute("INSERT OR REPLACE INTO control VALUES(1,?)", (reason,))
                state = "review"
            elif isinstance(error, DailyLimit):
                state, due = "queued", (int(now) // 86400 + 1) * 86400
                db.execute("UPDATE jobs SET tries=tries-1 WHERE id=?", (job["id"],))
            else:
                state = "dead" if job["tries"] >= max_tries else "queued"
                due = now + min(3600, 15 * 2 ** min(8, job["tries"] - 1))
            log(db, now, job["repo"], job["id"], reason)
        if result:
            for k, n in result.get("guards", {}).items():
                if n:
                    log(db, now, job["repo"], job["id"], k, n)
        if latest(db, job["repo_id"], job["issue"])["id"] != job["id"]:
            state = "superseded"
        if state == "dead":
            db.execute(
                "INSERT OR REPLACE INTO dead_letters VALUES(?,?,?,?)", (job["id"], now, job["tries"], reason)
            )
        db.execute(
            "UPDATE jobs SET state=?,reason=?,due=?,owner=NULL,until=NULL,result=? WHERE id=?",
            (state, reason, due, json.dumps(result) if result else None, job["id"]),
        )


def reserve(path, job, run, turn, now, amount, limit):
    day = date_key(now)
    n = ceil(amount * NANO - 1e-7)
    with transaction(path) as db:
        lease = db.execute(
            "SELECT 1 FROM jobs WHERE id=? AND owner=? AND state='running' AND until>?",
            (job["id"], job["owner"], now),
        ).fetchone()
        if not lease or db.execute("SELECT 1 FROM control").fetchone():
            raise RuntimeError("Worker lease is no longer active.")
        prev = db.execute(
            "SELECT coalesce(sum(coalesce(actual,ceiling)),0) FROM fees WHERE repo_id=? AND day=?",
            (job["repo_id"], day),
        ).fetchone()[0]
        if prev + n > int(limit * NANO):
            raise DailyLimit
        db.execute(
            "INSERT INTO fees VALUES(?,?,?,?,?,?,NULL)", (run, turn, job["repo_id"], job["id"], day, n)
        )


def settle(path, run, turn, amount):
    n = round(amount * NANO)
    with transaction(path) as db:
        if (
            db.execute(
                "UPDATE fees SET actual=? WHERE run=? AND turn=? AND actual IS NULL AND ceiling>=?",
                (n, run, turn, n),
            ).rowcount
            != 1
        ):
            raise ValueError("Charge does not match its reservation.")
