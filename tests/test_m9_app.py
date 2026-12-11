import base64
import copy
import hmac
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Thread
from time import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m2_tools import canonical
from m3_agent import conservative
from m9_agent import delivery, one, review_issue
from m9_github import AppAPI, collect_reactions, preview, publish
from m9_history import sync
from m9_queue import (
    DailyLimit,
    claim,
    finish,
    init,
    policy,
    receive,
    reserve,
    settle,
    transaction,
)
from m9_server import server, summary
from model_identity import ModelChanged

REPO = "team/demo"
T0 = "2026-09-03T08:00:00Z"
CFG = {
    "hourly_jobs": 5,
    "daily_cny": 0.1,
    "attempts": 2,
    "repositories": {
        REPO: {"repository_id": 8, "installation_id": 9, "maintainers": [15], "labels": {"bug": "defect"}}
    },
}
RESULT = {
    "answer": {**conservative(), "label": "bug"},
    "steps": [],
    "links": ["https://github.com/team/demo/issues/1"],
    "guards": {},
    "source": "installation",
}
KEY = b"example webhook test signing secret only"


def event(num=1, action="opened"):
    return {
        "repository": {"full_name": REPO, "id": 8, "private": False},
        "installation": {"id": 9},
        "action": action,
        "issue": {
            "number": num,
            "created_at": T0,
            "updated_at": T0,
            "state": "open",
            "title": "Documentation example",
            "body": "A public example.",
            "labels": [],
        },
        "sender": {"id": 15, "type": "User"},
    }


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "queue.sqlite"
    init(p)
    return p


def accept(db, cfg, payload, guid=None, now=0):
    return receive(db, cfg, guid or str(uuid4()), "issues", payload, canonical(payload), now)


@contextmanager
def listener(role, db, cfg, tmp_path, similar=None, *, preview_reported_source=False):
    with server(role, 0, db, lambda: cfg, KEY, tmp_path, similar=similar,
                preview_reported_source=preview_reported_source) as srv:
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}"
        finally:
            srv.shutdown()
            t.join()


def test_similar_lookup_only_runs_on_request_and_preserves_publication(db, tmp_path):
    cfg = copy.deepcopy(CFG)
    accept(db, cfg, event())
    job = claim(db, cfg, 1)
    archived_result = {**RESULT, "source": "historical_rehearsal"}
    finish(db, job, 2, result=archived_result)
    op = build_opener(ProxyHandler({}))

    class Lookup:
        settings = {"on_demand": "fusion"}
        calls = 0

        def reported_source(self, queued, result):
            assert queued["id"] == job["id"] and result == archived_result
            return {"path": "src/module.py", "url": f"https://github.com/{REPO}/blob/" + "a"*40 + "/src/module.py#L1-L3"}

        def query(self, queued, result, runs):
            self.calls += 1
            assert queued["id"] == job["id"] and queued["repo"] == REPO and not runs
            return [{"issue": 7, "url": f"https://github.com/{REPO}/issues/7"}]

    lookup = Lookup()
    with transaction(db) as conn:
        saved = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
    original = preview(saved, policy(cfg, REPO))
    with listener("dashboard", db, cfg, tmp_path, lookup) as url:
        assert "reported_source" not in json.load(op.open(url + "/api/jobs/" + str(job["id"])))
    with listener("dashboard", db, cfg, tmp_path, lookup, preview_reported_source=True) as url:
        api = url + "/api/jobs/" + str(job["id"])
        detail = json.load(op.open(api))
        assert detail["can_search_similar"] and lookup.calls == 0
        assert detail["reported_source"]["path"] == "src/module.py" and detail["answer"] == RESULT["answer"]
        assert json.load(op.open(api + "/similar"))["candidates"][0]["issue"] == 7
        cfg["repositories"][REPO]["installation_id"] += 1
        with pytest.raises(HTTPError, match="404"):
            op.open(api + "/similar")
    with transaction(db) as conn:
        after = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
    assert lookup.calls == 1 and saved["result"] == after["result"]
    assert preview(after, policy(CFG, REPO)) == original


def test_signed_http_binds_repo_installation_and_dashboard(db, tmp_path):
    op = build_opener(ProxyHandler({}))
    with listener("hook", db, CFG, tmp_path) as url, listener("dashboard", db, CFG, tmp_path) as dash:

        def send(obj, valid, guid=None):
            b = canonical(obj)
            h = {
                "X-GitHub-Event": "issues",
                "X-GitHub-Delivery": guid or str(uuid4()),
                "X-Hub-Signature-256": "sha256=" + hmac.digest(KEY if valid else b"other", b, "sha256").hex(),
            }
            with op.open(Request(url + "/webhook", b, headers=h)) as r:
                return json.load(r)["status"]

        with pytest.raises(HTTPError, match="401"):
            send(event(), False)
        guid = str(uuid4())
        assert send(event(), True, guid) == "queued" and send(event(), True, guid) == "duplicate"
        assert send(event(), True) == "unchanged"
        for field, k, val in (
            ("repository", "private", True),
            ("repository", "id", 88),
            ("installation", "id", 18),
        ):
            v = event(2)
            v[field][k] = val
            assert send(v, True) == "ignored"
        with pytest.raises(HTTPError, match="400"):
            send(event(3), True, guid)
        with pytest.raises(HTTPError, match="404"):
            op.open(url + "/api/overview")
        with pytest.raises(HTTPError, match="403"):
            op.open(Request(dash + "/api/overview", headers={"Host": "untrusted.invalid"}))
        assert json.load(op.open(dash + "/api/overview"))["events"][0]["kind"] == "invalid_signature"
        assert json.load(op.open(dash + "/api/overview"))["states"] == {"queued": 1}
    init(db)
    assert claim(db, CFG, time())["issue"] == 1


def test_edit_supersedes_and_heartbeat_owner_cannot_finalize_new_lease(db):
    assert accept(db, CFG, event()) == "queued"
    first = claim(db, CFG, 0)
    e = event(action="edited")
    e["issue"].update(title="Updated title", updated_at="2026-09-03T08:05:00Z")
    assert accept(db, CFG, e) == "queued"
    finish(db, first, 4, result=RESULT)
    assert accept(db, CFG, event()) == "unchanged"
    advanced = copy.deepcopy(e)
    advanced["issue"]["updated_at"] = "2026-09-03T08:07:00Z"
    assert accept(db, CFG, advanced) == "unchanged"
    old = copy.deepcopy(e)
    old["issue"].update(title="Late", updated_at="2026-09-03T08:06:00Z")
    assert accept(db, CFG, old) == "unchanged"
    second = claim(db, CFG, 5)
    replacement = claim(db, CFG, 190)
    assert second["id"] == replacement["id"] and second["owner"] != replacement["owner"]
    finish(db, second, 191, result={**RESULT, "source": "stale"})
    finish(db, replacement, 191, result=RESULT)
    assert summary(db, CFG)["states"] == {"superseded": 1, "done": 1}


def test_rate_limits_retry_and_dead_letter_persist(db):
    cfg = copy.deepcopy(CFG)
    cfg["hourly_jobs"] = 1
    accept(db, cfg, event())
    accept(db, cfg, event(2))

    def failure(*_):
        raise TimeoutError

    one(db, cfg, failure, lambda: 0)
    assert claim(db, cfg, 16) is None
    with transaction(db) as con:
        assert con.execute("SELECT due FROM jobs WHERE id=1").fetchone()[0] == 15
    job = claim(db, cfg, 3601)
    assert job["id"] == 2
    finish(db, job, 3601, result=RESULT)
    one(db, cfg, failure, lambda: 7202)
    assert summary(db, cfg)["states"] == {"dead": 1, "done": 1}
    with transaction(db) as con:
        assert tuple(con.execute("SELECT attempts,reason FROM dead_letters").fetchone()) == (
            2,
            "TimeoutError",
        )


def test_daily_reservations_concurrency_and_model_change_halt(db):
    for i in (1, 2):
        accept(db, CFG, event(i))
    jobs = [claim(db, CFG, 0), claim(db, CFG, 0)]

    def attempt(j):
        try:
            reserve(db, j, j["owner"], 1, 0, 0.08, 0.1)
        except DailyLimit:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        success = list(pool.map(attempt, jobs))
    assert sum(success) == 1
    winner = jobs[success.index(True)]
    settle(db, winner["owner"], 1, 0.03)
    other = jobs[success.index(False)]
    reserve(db, other, other["owner"], 1, 0, 0.06, 0.1)
    with pytest.raises(DailyLimit):
        reserve(db, other, other["owner"], 2, 0, 0.02, 0.1)
    finish(db, other, 2, error=DailyLimit())
    assert summary(db, CFG)["costs"] == [{"day": "1970-01-01", "confirmed": 0.03, "unconfirmed": 0.06}]
    finish(db, winner, 3, error=ModelChanged("model changed"))
    assert claim(db, CFG, 86401) is None and summary(db, CFG)["paused"] == "ModelChanged"


class FakeGithub:
    def __init__(self):
        self.issue = event()["issue"]
        self.comments = []
        self.votes = []
        self.writes = []
        self.lose = False

    def call(self, p, path, method="GET", body=None):
        if method == "GET":
            if "/labels/" in path:
                return {"name": "defect"}
            return copy.deepcopy(self.issue)
        self.writes.append((method, path))
        if path.endswith("/labels"):
            self.issue["labels"].append({"name": body["labels"][0]})
            return self.issue["labels"]
        if method == "PATCH":
            self.comments[0]["body"] = body["body"]
        else:
            self.comments.append({"id": 77, "user": {"id": 10}, "body": body["body"]})
        if self.lose:
            raise TimeoutError("lost reply")
        return self.comments[0]

    def pages(self, p, path):
        return iter(self.votes if path.endswith("/reactions") else self.comments)


def processed(db, mode):
    cfg = copy.deepcopy(CFG)
    p = cfg["repositories"][REPO]
    if mode != "dry_run":
        p.update(mode=mode, consent="Written permission kept by test maintainer", bot_user_id=10)
    accept(db, cfg, event())
    job = claim(db, cfg, 0)
    finish(db, job, 1, result=RESULT)
    with transaction(db) as con:
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        _, digest = preview(row, policy(cfg, REPO))
    return cfg, job["id"], digest


def test_review_uses_an_earlier_search_and_a_verified_read(tmp_path):
    job = {"repo": REPO, "issue": 99, "created": T0}
    item = {"issue": 7, "ref": "issue#7", "created_at": "2026-08-01T00:00:00Z"}
    objects = tmp_path / "objects"
    objects.mkdir()

    def event_with_data(step, tool, data, repo=REPO):
        blob = canonical({"ok": True, "repo": repo, "as_of": T0, "data": data})
        digest = sha256(blob).hexdigest()
        (objects / digest).write_bytes(blob)
        return {
            "step": step, "decision": "tool_result", "prompt_tokens": 4, "completion_tokens": 2,
            "tools": [{"name": tool, "result_sha256": digest, "refs": ["issue#999"]}],
        }

    search = event_with_data(1, "search_issues", {"hits": [item]})
    read = event_with_data(2, "read_issue", item)
    final = {
        "step": 3, "decision": "finalized", "forced_finish": True, "prompt_tokens": 4,
        "completion_tokens": 2, "tools": [{"name": "finish"}],
    }
    raw = {
        "answer": {**conservative(), "label": "bug"}, "trace": [search, read, final],
        "ungrounded": 0, "tokens": 18, "budget_exhausted": True, "elapsed_seconds": 3,
    }
    delivered = delivery(raw, tmp_path, job)
    assert delivered["review_issue"] == {
        "issue": 7, "url": f"https://github.com/{REPO}/issues/7",
        "rank": 1, "search_step": 1, "read_step": 2,
    }
    assert not delivered["links"] and not delivered["answer"]["duplicates"]
    flagged = {**raw, "answer": {**raw["answer"], "duplicates": [{"issue": 7, "evidence": "issue#7"}]}}
    proof = {"issue": 7, "url": f"https://github.com/{REPO}/issues/7", "best_rank": 1, "read": True}
    assert delivery(flagged, tmp_path, job)["duplicate_evidence"] == [proof]
    assert delivery({**flagged, "trace": [search, final]}, tmp_path, job)["duplicate_evidence"] == [
        {**proof, "read": False}
    ]
    for changes in (
        {"trace": [search, final]},
        {"trace": [read, search, final]},
        {"trace": [search, read, dict(final, forced_finish=False)]},
        {"trace": [search, read, dict(final, decision="forced_finish_unavailable")]},
        {"answer": conservative()},
        {"answer": {**raw["answer"], "duplicates": [{"issue": 7, "evidence": "issue#7"}]}},
        {"case_status": "transport_abstention"},
        {"elapsed_seconds": 121},
    ):
        assert delivery({**raw, **changes}, tmp_path, job)["review_issue"] is None
    foreign = event_with_data(2, "read_issue", item, repo="other/demo")
    with pytest.raises(ValueError, match="scope"):
        delivery({**raw, "trace": [search, foreign, final]}, tmp_path, job)
    (objects / read["tools"][0]["result_sha256"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="differs"):
        delivery(raw, tmp_path, job)


def test_review_limits_rank_time_and_identity():
    job = {"repo": REPO, "issue": 99, "created": T0}
    items = [
        {"issue": n, "ref": f"issue#{n}", "created_at": "2026-08-01T00:00:00Z"}
        for n in range(1, 7)
    ]
    searched = (1, "search_issues", {"hits": items})
    for invalid in (
        items[5], {**items[0], "created_at": T0}, {**items[0], "created_at": "invalid"},
        {**items[0], "ref": "issue#2"}, {**items[0], "issue": True},
    ):
        assert review_issue([searched, (2, "read_issue", invalid)], job) is None
    assert review_issue([searched, (2, "read_issue", items[0])], {**job, "issue": 1}) is None
    lead = review_issue([searched, (2, "read_issue", items[3]), (3, "read_issue", items[0])], job)
    assert (lead["issue"], lead["rank"]) == (4, 4)


def test_review_link_cannot_authorize_or_modify_a_publication(db):
    cfg, job, original = processed(db, "comment")
    result = {**RESULT, "review_issue": {"issue": 7, "url": f"https://github.com/{REPO}/issues/7"}}
    with transaction(db) as con:
        con.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job))
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        value, digest = preview(row, policy(cfg, REPO))
        assert digest == original and result["review_issue"]["url"] not in value["body"]
        con.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps({**result, "links": []}), job))
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        _, digest = preview(row, policy(cfg, REPO))
    api = FakeGithub()
    with pytest.raises(ValueError, match="evidence link"):
        publish(db, cfg, job, digest, api, 2)
    assert not api.writes


@pytest.mark.parametrize("mode", ["dry_run", "comment", "label"])
def test_publication_permissions_and_feedback(db, mode):
    cfg, job, digest = processed(db, mode)
    api = FakeGithub()
    with pytest.raises(ValueError):
        publish(db, cfg, job, "wrong", api, 4)
    if mode == "dry_run":
        with pytest.raises(ValueError):
            publish(db, cfg, job, digest, api, 4)
        assert not api.writes
        return
    assert publish(db, cfg, job, digest, api, 4) == "sent"
    assert publish(db, cfg, job, digest, api, 5) == "already_sent" and len(api.writes) == 1
    feedback = event(action="labeled" if mode == "comment" else "unlabeled")
    feedback["label"] = {"name": "defect"}
    accept(db, cfg, feedback)
    accept(db, cfg, feedback)
    if mode == "comment":
        assert "AI 建议，仅供参考" in api.comments[0]["body"]
        assert RESULT["links"][0] in api.comments[0]["body"]
        api.votes = [{"user": {"id": 15}, "content": "+1"}, {"user": {"id": 99}, "content": "-1"}]
        collect_reactions(db, cfg, api)
        assert summary(db, cfg)["feedback"] == {
            "up": 1,
            "down": 0,
            "adopted": 1,
            "suggested": 1,
            "applied": 0,
            "reverted": 0,
        }
        api.votes = []
        collect_reactions(db, cfg, api)
        assert summary(db, cfg)["feedback"]["up"] == 0
    else:
        assert summary(db, cfg)["feedback"]["reverted"] == 1 and summary(db, cfg)["feedback"]["applied"] == 1


def test_lost_comment_response_is_reconciled_without_second_post(db):
    cfg, job, digest = processed(db, "comment")
    api = FakeGithub()
    api.lose = True
    with pytest.raises(TimeoutError):
        publish(db, cfg, job, digest, api, 1)
    assert publish(db, cfg, job, digest, api, 2) == "sent" and len(api.writes) == 1


def test_changed_issue_and_rehearsal_cannot_publish(db):
    cfg, job, digest = processed(db, "comment")
    api = FakeGithub()
    api.issue["title"] = "Edited elsewhere"
    with pytest.raises(ValueError, match="revision"):
        publish(db, cfg, job, digest, api, 2)
    api.issue = event()["issue"]
    with transaction(db) as con:
        con.execute(
            "UPDATE jobs SET result=? WHERE id=?",
            (json.dumps({**RESULT, "source": "historical_rehearsal"}), job),
        )
    with pytest.raises(ValueError):
        publish(db, cfg, job, digest, api, 3)
    assert not api.writes


def test_consent_revoked_during_remote_read_blocks_the_write(db):
    cfg, job, digest = processed(db, "comment")
    revoked = copy.deepcopy(cfg)
    revoked["repositories"][REPO]["mode"] = "dry_run"
    versions = iter((cfg, revoked))
    api = FakeGithub()
    with pytest.raises(ValueError, match="superseded or paused"):
        publish(db, lambda: next(versions), job, digest, api, 1)
    assert not api.writes


def test_app_jwt_and_repository_scoped_permissions(tmp_path, monkeypatch):
    key, pub, sig = (tmp_path / n for n in ("temp.pem", "public.pem", "signature"))
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], capture_output=True, check=True)
    subprocess.run(
        ["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], capture_output=True, check=True
    )
    monkeypatch.setenv("IA_APP_CLIENT_ID", "example")
    monkeypatch.setenv("IA_APP_PRIVATE_KEY", str(key))
    api = AppAPI()

    def grant(url, method, token, body):
        assert (
            url.endswith("/app/installations/9/access_tokens")
            and method == "POST"
            and body["repository_ids"] == [8]
        )
        assert body["permissions"]["issues"] in {"read", "write"}
        header, claims, signature = token.split(".")
        assert json.loads(base64.urlsafe_b64decode(header + "==="))["alg"] == "RS256"
        values = json.loads(base64.urlsafe_b64decode(claims + "==="))
        assert values["iss"] == "example" and 0 < values["exp"] - values["iat"] <= 600
        sig.write_bytes(base64.urlsafe_b64decode(signature + "==="))
        subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sig)],
            input=(header + "." + claims).encode(),
            capture_output=True,
            check=True,
        )
        return {
            "value": {
                "expires_at": "2099-01-01T00:00:00Z",
                "token": "fixture-" + body["permissions"]["issues"],
            }
        }

    monkeypatch.setattr(api, "fetch", grant)
    p = policy(CFG, REPO)
    assert api.token(p) == "fixture-read" and api.token(p, True) == "fixture-write" and len(api.tokens) == 2


def test_live_index_rejects_unenrolled_repository_before_touching_files(tmp_path):
    class OtherRepo:
        def call(self, *args):
            return {"id": 999, "full_name": REPO, "private": False}

    with pytest.raises(ValueError, match="enrolled"):
        sync(tmp_path, REPO, policy(CFG, REPO), OtherRepo(), T0)
    assert not list(tmp_path.iterdir())
