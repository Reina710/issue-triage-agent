"""Signed webhook receiver and a separate, loopback-only read-only React dashboard."""

import hmac
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import time
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from m9_queue import NANO, log, policy, receive, transaction


def summary(path, settings, repo=None):
    repos = {r: policy(settings, r)["mode"] for r in sorted(settings["repositories"])}
    if repo and repo not in repos:
        raise ValueError("Unknown repository.")
    chosen = [repo] if repo else list(repos)
    marks = ",".join("?" for _ in chosen) or "NULL"
    with transaction(path) as db:
        scope = " WHERE j.repo IN (" + marks + ")"
        jobs = [
            dict(r)
            for r in db.execute(
                "SELECT j.id,j.repo,j.issue,j.title,j.updated,j.state,j.tries,j.reason,coalesce((SELECT sum(actual) FROM fees f WHERE f.job=j.id),0) / ? AS fee FROM jobs j"
                + scope
                + " ORDER BY j.id DESC LIMIT 200",
                (float(NANO), *chosen),
            )
        ]
        totals = {
            r[0]: r[1]
            for r in db.execute("SELECT j.state,count(*) FROM jobs j" + scope + " GROUP BY j.state", chosen)
        }
        costs = [
            dict(r)
            for r in db.execute(
                "SELECT f.day,coalesce(sum(f.actual),0)/? AS confirmed, sum(CASE WHEN f.actual IS NULL THEN f.ceiling ELSE 0 END)/? AS unconfirmed FROM fees f JOIN jobs j ON j.id=f.job"
                + scope
                + " GROUP BY f.day ORDER BY f.day",
                (float(NANO), float(NANO), *chosen),
            )
        ]
        guard_scope = " WHERE repo=?" if repo else " WHERE repo='' OR repo IN (" + marks + ")"
        guards = [
            dict(r)
            for r in db.execute(
                "SELECT at,repo,job,kind,n FROM audit" + guard_scope + " ORDER BY id DESC LIMIT 120", chosen
            )
        ]
        votes = {
            r[0]: r[1]
            for r in db.execute(
                "SELECT v.vote,count(*) FROM reactions v JOIN jobs j ON j.id=v.job"
                + scope
                + " GROUP BY v.vote",
                chosen,
            )
        }
        denom = db.execute(
            "SELECT count(*) FROM publications p JOIN jobs j ON j.id=p.job"
            + scope
            + " AND p.mode='label' AND p.state='sent' AND p.label_applied=1",
            chosen,
        ).fetchone()[0]
        reverted = db.execute(
            "SELECT count(*) FROM label_feedback l JOIN jobs j ON j.id=l.job JOIN publications p ON p.job=j.id"
            + scope
            + " AND l.action='unlabeled' AND p.label_applied=1",
            chosen,
        ).fetchone()[0]
        endorsed = db.execute(
            "SELECT count(DISTINCT l.job) FROM label_feedback l JOIN jobs j ON j.id=l.job JOIN publications p ON p.job=j.id"
            + scope
            + " AND l.action='labeled' AND p.mode='comment'",
            chosen,
        ).fetchone()[0]
        suggested = db.execute(
            "SELECT count(*) FROM publications p JOIN jobs j ON j.id=p.job"
            + scope
            + " AND p.mode='comment' AND p.state='sent' AND p.label IS NOT NULL",
            chosen,
        ).fetchone()[0]
        pause = db.execute("SELECT reason FROM control").fetchone()
    return {
        "repositories": repos,
        "states": totals,
        "jobs": jobs,
        "costs": costs,
        "events": guards,
        "feedback": {
            "up": votes.get("+1", 0),
            "down": votes.get("-1", 0),
            "reverted": reverted,
            "applied": denom,
            "adopted": endorsed,
            "suggested": suggested,
        },
        "paused": pause[0] if pause else None,
    }


def handler(role, path, config, secret, assets, clock=time, *, similar=None, preview_reported_source=False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "IssueTriage"

        def log_message(self, *args):
            pass

        def send(self, status, data, kind="application/json; charset=utf-8"):
            body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=True).encode()
            self.send_response(status)
            for k, v in {
                "Content-Type": kind,
                "Content-Length": str(len(body)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'",
                "X-Frame-Options": "DENY",
            }.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if role != "hook" or self.path != "/webhook":
                return self.send(404, {})
            try:
                n = int(self.headers.get("Content-Length", "-1"))
                if not 0 < n <= 1024 * 1024 or self.headers.get("Transfer-Encoding"):
                    return self.send(413, {})
                self.connection.settimeout(10)
                raw = self.rfile.read(n)
                sig = self.headers.get("X-Hub-Signature-256", "")
                if (
                    len(raw) != n
                    or not re.fullmatch(r"sha256=[a-f0-9]{64}", sig)
                    or not hmac.compare_digest("sha256=" + hmac.digest(secret, raw, "sha256").hex(), sig)
                ):
                    with transaction(path) as db:
                        now = clock()
                        prior = db.execute(
                            "SELECT id FROM audit WHERE repo='' AND kind='invalid_signature' AND at>=? ORDER BY id DESC LIMIT 1",
                            (now - 60,),
                        ).fetchone()
                        if prior:
                            db.execute("UPDATE audit SET n=n+1 WHERE id=?", (prior[0],))
                        else:
                            log(db, now, "", None, "invalid_signature")
                    return self.send(401, {"error": "invalid_signature"})
                guid = str(UUID(self.headers.get("X-GitHub-Delivery", "")))
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise TypeError("Expected a JSON object.")
                status = receive(
                    path, config(), guid, self.headers.get("X-GitHub-Event", ""), data, raw, clock()
                )
            except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                return self.send(400, {"error": "invalid_delivery"})
            return self.send(202, {"status": status})

        def do_GET(self):
            if role != "dashboard":
                return self.send(404, {})
            if self.headers.get("Host", "").lower() not in {
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            }:
                return self.send(403, {})
            u = urlsplit(self.path)
            if u.path == "/api/overview":
                try:
                    return self.send(200, summary(path, config(), parse_qs(u.query).get("repo", [None])[0]))
                except ValueError:
                    return self.send(400, {})
            match = re.fullmatch(r"/api/jobs/([1-9]\d{0,16})(/similar)?", u.path)
            if match:
                settings = config()
                with transaction(path) as db:
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (int(match[1]),)).fetchone()
                    if not row or row["repo"] not in settings["repositories"] or not row["result"]:
                        return self.send(404, {})
                    p = policy(settings, row["repo"])
                    if row["repo_id"] != p["repository_id"] or row["installation"] != p["installation_id"]:
                        return self.send(404, {})
                    job = dict(row)
                    runs = [r[0] for r in db.execute("SELECT DISTINCT run FROM fees WHERE job=?", (job["id"],))] if match[2] else []
                result = json.loads(job["result"])
                enabled = similar is not None and bool(similar.settings["on_demand"])
                if not match[2]:
                    detail = {**result, "can_search_similar": enabled}
                    if (preview_reported_source and result.get("source") == "historical_rehearsal"
                            and job["state"] == "done" and similar is not None):
                        reported = similar.reported_source(job, result)
                        if reported:
                            detail["reported_source"] = reported
                    return self.send(200, detail)
                if not enabled:
                    return self.send(404, {})
                try:
                    candidates = similar.query(job, result, runs)
                except (OSError, ValueError, KeyError, RuntimeError):
                    return self.send(503, {"error": "historical_search_unavailable"})
                return self.send(200, {"candidates": candidates})
            static = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8"),
            }
            if u.path in static:
                file, kind = static[u.path]
                if (assets / file).is_file():
                    return self.send(200, (assets / file).read_bytes(), kind)
            return self.send(404, {})

    return Handler


def server(role, port, path, config, secret, assets, *, similar=None, preview_reported_source=False):
    return ThreadingHTTPServer(("127.0.0.1", port), handler(role, path, config, secret, assets, similar=similar,
                                                            preview_reported_source=preview_reported_source))
