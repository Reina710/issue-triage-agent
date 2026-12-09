"""Metered Bailian tool calls with a durable reservation and snapshot verification."""

import json
import os
import sqlite3
from hashlib import sha256
from threading import RLock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from m1_probe import chat_endpoint
from m2_tools import canonical
from model_identity import ModelChanged, verify_response


class BudgetLimit(RuntimeError):
    pass


class ReconciliationRequired(RuntimeError):
    pass


_accounting = RLock()
_inflight = set()


def input_bound(payload):
    # UTF-8 byte bound plus room for server-side message and function formatting.
    return len(canonical(payload)) + 512 + 96 * len(payload["messages"])


def charge(model, prompt, output):
    if type(prompt) is not int or type(output) is not int or min(prompt, output) < 0:
        raise ValueError("Missing or invalid billed token usage.")
    tier = next(t for t in model["pricing_cny_per_million"]["tiers"] if prompt <= t["max_prompt_tokens"])
    return (prompt * tier["uncached_input"] + output * tier["output"]) / 1_000_000


def ledger_total(db):
    total = 0
    for table in ("contamination", "bailian_probes", "agent_calls", "transport_costs"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            total += db.execute(f"SELECT coalesce(sum(cny_ceiling),0) FROM {table}").fetchone()[0]
    return total


class Bailian:
    def __init__(self, config, data_dir, secret, send=None):
        self.model = config["model"]
        self.secret = secret
        self.endpoint = chat_endpoint(self.model)
        self.lock = data_dir / "bailian-identity.json"
        self.cap = min(
            float(os.environ.get("IA_BUDGET_CNY", config["budget"]["IA_BUDGET_CNY"])),
            config["budget"]["IA_BUDGET_CNY"],
        )
        if not 0 < self.cap <= config["budget"]["IA_BUDGET_CNY"]:
            raise ValueError("Invalid IA_BUDGET_CNY.")
        self.send = send or self.request
        self.db_path = (data_dir / "model-ledger.sqlite").resolve()
        self.db = sqlite3.connect(self.db_path, timeout=20, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS agent_calls (
          run TEXT, turn INTEGER, payload_sha TEXT NOT NULL, state TEXT NOT NULL, cny_ceiling REAL NOT NULL,
          usage_json TEXT, result_json TEXT, elapsed REAL, request_id TEXT, PRIMARY KEY(run,turn))""")

    def close(self):
        self.db.close()

    def request(self, payload, timeout):
        req = Request(
            self.endpoint,
            data=canonical(payload),
            headers={"Authorization": f"Bearer {self.secret}", "Content-Type": "application/json"},
        )
        with urlopen(req, timeout=timeout) as response:
            return json.load(response)

    def call(self, run, turn, payload, timeout):
        fingerprint = sha256(canonical(payload)).hexdigest()
        bound = input_bound(payload)
        reserve = charge(self.model, bound, payload["max_tokens"])
        key = self.db_path, run, turn
        with _accounting, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            unresolved = self.db.execute(
                "SELECT run,turn,state FROM agent_calls WHERE state!='done'"
            ).fetchall()
            if any(state != "reserved" or (self.db_path, r, t) not in _inflight for r, t, state in unresolved):
                raise ReconciliationRequired("An agent call has unresolved usage or a changed snapshot.")
            if (
                self.db.execute("SELECT 1 FROM sqlite_master WHERE name='bailian_probes'").fetchone()
                and self.db.execute("SELECT 1 FROM bailian_probes WHERE state!='done' LIMIT 1").fetchone()
            ):
                raise ReconciliationRequired("An earlier probe needs reconciliation.")
            row = self.db.execute(
                "SELECT payload_sha, result_json FROM agent_calls WHERE run=? AND turn=?", (run, turn)
            ).fetchone()
            if row:
                if key in _inflight:
                    raise ReconciliationRequired("The same issue and turn already have a live request.")
                if row[0] != fingerprint:
                    raise ReconciliationRequired("Replay would use a different request at the same turn.")
                return json.loads(row[1])
            if ledger_total(self.db) + reserve > self.cap:
                raise BudgetLimit("Experiment spending limit reached.")
            self.db.execute(
                "INSERT INTO agent_calls(run,turn,payload_sha,state,cny_ceiling) VALUES (?,?,?,'reserved',?)",
                (run, turn, fingerprint, reserve),
            )
            _inflight.add(key)
        try:
            return self.complete(run, turn, payload, timeout, bound, reserve)
        finally:
            with _accounting:
                _inflight.discard(key)

    def complete(self, run, turn, payload, timeout, bound, reserve):
        started = monotonic()
        try:
            for attempt in range(4):
                try:
                    reply = self.send(payload, max(0.1, timeout - (monotonic() - started)))
                    break
                except HTTPError as rejection:
                    pause = min(10, 2**attempt)
                    if rejection.code != 429 or attempt == 3 or monotonic() - started + pause + 1 >= timeout:
                        raise
                    sleep(pause)
        except HTTPError as error:
            if error.code in (400, 401, 403, 404, 422, 429):
                with _accounting, self.db:
                    self.db.execute("DELETE FROM agent_calls WHERE run=? AND turn=?", (run, turn))
            raise
        with _accounting:
            return self.accept(run, turn, payload, reply, monotonic() - started, bound, reserve)

    def accept(self, run, turn, payload, reply, elapsed, bound, reserve):
        try:
            if self.db.execute("SELECT 1 FROM agent_calls WHERE state='model_changed' LIMIT 1").fetchone():
                raise ModelChanged("A concurrent request observed a model change.")
            verify_response(self.model, reply, self.lock)
        except ModelChanged:
            with self.db:
                self.db.execute(
                    "UPDATE agent_calls SET state='model_changed', request_id=?, usage_json=? "
                    "WHERE run=? AND turn=?",
                    (reply.get("id"), json.dumps(reply.get("usage")), run, turn),
                )
            raise
        usage = reply["usage"]
        prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
        cost = charge(self.model, prompt, output)
        if prompt > bound or output > payload["max_tokens"] or cost > reserve + 1e-12:
            raise ReconciliationRequired("Reported usage exceeded the reservation.")
        cc = reply["choices"][0]
        calls = [
            {
                "id": c["id"],
                "type": "function",
                "function": {"name": c["function"]["name"], "arguments": c["function"]["arguments"]},
            }
            for c in (cc["message"].get("tool_calls") or [])
        ]
        result = {
            "calls": calls,
            "finish_reason": cc.get("finish_reason"),
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
            "cny_ceiling": cost,
            "elapsed": round(elapsed, 3),
        }
        with self.db:
            self.db.execute(
                "UPDATE agent_calls SET state='done', cny_ceiling=?, usage_json=?, result_json=?, "
                "elapsed=?, request_id=? WHERE run=? AND turn=?",
                (cost, json.dumps(usage), json.dumps(result), elapsed, reply.get("id"), run, turn),
            )
        return result
