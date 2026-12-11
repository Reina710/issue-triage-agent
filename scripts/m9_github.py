"""GitHub App authentication, scoped installation access and confirmed per-issue output."""

import base64
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request

from github_transport import history_open
from m2_tools import canonical
from m9_queue import latest, number, policy, transaction

API = "https://api.github.com"


def encoded(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


class AppAPI:
    def __init__(self):
        self.open = history_open()
        self.tokens = {}

    def jwt(self):
        now = int(time.time())
        issuer = os.environ["IA_APP_CLIENT_ID"]
        key = Path(os.environ["IA_APP_PRIVATE_KEY"]).resolve(strict=True)
        header = encoded(canonical({"alg": "RS256", "typ": "JWT"}))
        claims = encoded(canonical({"iss": issuer, "iat": now - 60, "exp": now + 480}))
        data = header + b"." + claims
        signed = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key)],
            input=data,
            capture_output=True,
            timeout=10,
            check=True,
        )
        return (data + b"." + encoded(signed.stdout)).decode("ascii")

    def fetch(self, url, method, token, body=None):
        if (urlsplit(url).scheme, urlsplit(url).netloc) != ("https", "api.github.com"):
            raise ValueError("Invalid GitHub API destination.")
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "User-Agent": "issue-triage-agent-M9",
            "X-GitHub-Api-Version": "2026-03-10",
            "Content-Type": "application/json",
        }
        req = Request(url, data=canonical(body) if body is not None else None, headers=headers, method=method)
        with self.open(req, timeout=25) as response:
            blob = response.read()
            match = re.search(r'<([^>]+)>;\s*rel="next"', response.headers.get("Link", ""))
            return {
                "value": json.loads(blob) if blob else None,
                "next": match[1] if match else None,
                "has_next": bool(match),
            }

    def token(self, p, write=False):
        k = p["installation_id"], p["repository_id"], write
        if k not in self.tokens or self.tokens[k][0] <= time.time():
            perms = {"issues": "write" if write else "read", "contents": "read"}
            t = self.fetch(
                f"{API}/app/installations/{k[0]}/access_tokens",
                "POST",
                self.jwt(),
                {"repository_ids": [k[1]], "permissions": perms},
            )["value"]
            from datetime import datetime

            self.tokens[k] = datetime.fromisoformat(t["expires_at"]).timestamp() - 90, t["token"]
        return self.tokens[k][1]

    def call(self, p, path, method="GET", body=None):
        return self.fetch(API + path, method, self.token(p, method != "GET"), body)["value"]

    def pages(self, p, path):
        url = API + path + "?per_page=100"
        while url:
            if urlsplit(url).path != path:
                raise ValueError("Unexpected pagination target.")
            page = self.fetch(url, "GET", self.token(p))
            yield from page["value"]
            url = page["next"]


def marker(job):
    return f"<!-- issue-triage-agent:{job['repo_id']}:{job['issue']} -->"


def preview(job, p):
    result = json.loads(job["result"])
    ans = result["answer"]
    mode = p["mode"]
    label = p["labels"].get(ans["label"])
    lines = ["AI 建议，仅供参考。", f"建议分类为 {ans['label']}。"]
    if ans["needs_info"]:
        lines.append("需要维护者补充信息后复核。")
    if result["links"]:
        lines.append("可核查的证据")
        lines.extend(f"- {link}" for link in result["links"])
    lines.append(marker(job))
    body = "\n\n".join(lines)
    value = {
        "job": job["id"],
        "repo": job["repo"],
        "repo_id": job["repo_id"],
        "installation": job["installation"],
        "issue": job["issue"],
        "revision": job["content"],
        "mode": mode,
        "body": body if mode == "comment" else None,
        "label": label,
        "policy_sha256": hashlib.sha256(canonical(p)).hexdigest(),
    }
    return value, hashlib.sha256(canonical(value)).hexdigest()


def publish(dbfile, settings, job_id, approved, api, now):
    """An uncertain POST is reconciled by observing the App's own issue marker. Never resend it blindly."""
    with transaction(dbfile) as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or row["state"] != "done" or db.execute("SELECT 1 FROM control").fetchone():
            raise ValueError("Result unavailable for publication.")
        p = policy(settings() if callable(settings) else settings, row["repo"])
        value, digest = preview(row, p)
        if (p["repository_id"], p["installation_id"]) != (row["repo_id"], row["installation"]) or latest(
            db, row["repo_id"], row["issue"]
        )["id"] != job_id:
            raise ValueError("Repository or issue revision changed.")
        if p["mode"] == "comment" and not json.loads(row["result"])["links"]:
            raise ValueError("A public suggestion requires at least one observed evidence link.")
        if (
            p["mode"] == "dry_run"
            or row["intake_mode"] != p["mode"]
            or json.loads(row["result"]).get("source") != "installation"
            or (p["mode"] == "label" and not value["label"])
            or approved != digest
        ):
            raise ValueError("This exact repository action has not been approved.")
        job = dict(row)
        saved = db.execute("SELECT * FROM publications WHERE job=?", (job_id,)).fetchone()
        if saved and (saved["digest"] != digest or saved["mode"] != p["mode"]):
            raise ValueError("The approved destination or output changed.")
        if saved and saved["state"] == "sent":
            return "already_sent"

    def register_send():
        with transaction(dbfile) as db:
            if (
                (callable(settings) and policy(settings(), job["repo"]) != p)
                or db.execute("SELECT 1 FROM control").fetchone()
                or latest(db, job["repo_id"], job["issue"])["id"] != job_id
            ):
                raise ValueError("Publication superseded or paused.")
            return bool(
                db.execute(
                    "INSERT OR IGNORE INTO publications(job,mode,digest,state,started,label) VALUES(?,?,?,'sending',?,?)",
                    (job_id, p["mode"], digest, now, value["label"]),
                ).rowcount
            )

    prefix = f"/repos/{job['repo']}"
    issue_path = f"{prefix}/issues/{job['issue']}"
    current = api.call(p, issue_path)
    if (
        number(current["number"]) != job["issue"]
        or "pull_request" in current
        or current.get("state") != "open"
        or hashlib.sha256(canonical([current["title"], current["body"] or ""])).hexdigest() != job["content"]
    ):
        raise ValueError("The live issue is no longer the approved revision.")
    remote_id = None
    applied = 0
    if p["mode"] == "comment":
        prior = [
            c
            for c in api.pages(p, issue_path + "/comments")
            if c["user"]["id"] == p["bot_user_id"] and marker(job) in (c["body"] or "").splitlines()
        ]
        if len(prior) > 1:
            raise ValueError("Conflicting App comments need maintainer review.")
        if prior and prior[0]["body"] == value["body"]:
            remote_id = number(prior[0]["id"])
        elif saved or not register_send():
            return "uncertain"
        elif prior:
            remote_id = number(
                api.call(
                    p, f"{prefix}/issues/comments/{number(prior[0]['id'])}", "PATCH", {"body": value["body"]}
                )["id"]
            )
        else:
            remote_id = number(api.call(p, issue_path + "/comments", "POST", {"body": value["body"]})["id"])
    else:
        labels = {x["name"] for x in current["labels"]}
        if value["label"] in labels:
            # An ambiguous earlier request cannot establish who added the label.
            applied = 0
        elif saved:
            return "uncertain"
        else:
            api.call(p, prefix + "/labels/" + quote(value["label"], safe=""))
            if not register_send():
                return "uncertain"
            api.call(p, issue_path + "/labels", "POST", {"labels": [value["label"]]})
            applied = 1
    with transaction(dbfile) as db:
        db.execute(
            "INSERT OR IGNORE INTO publications(job,mode,digest,state,started,label) VALUES(?,?,?,'sending',?,?)",
            (job_id, p["mode"], digest, now, value["label"]),
        )
        db.execute(
            "UPDATE publications SET state='sent',remote_id=coalesce(remote_id,?),label_applied=max(label_applied,?) WHERE job=? AND digest=?",
            (remote_id, applied, job_id, digest),
        )
    return "sent"


def collect_reactions(dbfile, settings, api):
    with transaction(dbfile) as db:
        rows = db.execute(
            "SELECT p.job,p.remote_id,j.repo,j.repo_id,j.installation FROM publications p JOIN jobs j ON j.id=p.job WHERE p.state='sent' AND p.remote_id IS NOT NULL AND p.job=(SELECT max(other.job) FROM publications other WHERE other.remote_id=p.remote_id AND other.state='sent')"
        ).fetchall()
    for r in rows:
        if r["repo"] not in settings["repositories"]:
            continue
        p = policy(settings, r["repo"])
        if (p["repository_id"], p["installation_id"]) != (r["repo_id"], r["installation"]):
            continue
        votes = {
            (r["job"], v["user"]["id"], v["content"])
            for v in api.pages(p, f"/repos/{r['repo']}/issues/comments/{r['remote_id']}/reactions")
            if v["content"] in {"+1", "-1"} and v["user"]["id"] in p["maintainers"]
        }
        with transaction(dbfile) as db:
            db.execute(
                "DELETE FROM reactions WHERE job IN (SELECT job FROM publications WHERE remote_id=?)",
                (r["remote_id"],),
            )
            db.executemany("INSERT INTO reactions VALUES(?,?,?)", votes)
    return len(rows)
