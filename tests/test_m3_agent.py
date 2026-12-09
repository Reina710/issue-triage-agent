import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m2_tools import Tools
from m3_agent import FINISH_VALIDATOR, Runner, check_finish, conservative
from m3_bailian import Bailian, BudgetLimit, ReconciliationRequired, ledger_total
from model_identity import ModelChanged

CONFIG = json.loads((ROOT / "configs/experiment.json").read_text(encoding="utf8"))
NOW = "2026-03-01T00:00:00Z"


def call(name, args):
    return [{"id": "tool-1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]


def finish(**fields):
    return {**conservative(), "as_of": NOW, "label": "bug", "needs_info": False, "missing_info": [], **fields}


class MockClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.payloads = []

    def call(self, run, turn, payload, timeout):
        self.payloads.append(deepcopy(payload))
        return {
            "calls": next(self.responses),
            "prompt_tokens": 80,
            "completion_tokens": 20,
            "cny_ceiling": 0.001,
            "elapsed": 0.02,
            "cached_tokens": 0,
        }


class StandIn:
    as_of = NOW
    repository = SimpleNamespace(repo="local/demo")

    def __init__(self):
        self.times = 0

    def call(self, name, args, deadline):
        self.times += 1
        if name == "search_issues" and isinstance(args.get("query"), str):
            return {"ok": True, "data": {"hits": [{"issue": 6, "ref": "issue#6"}]}}
        return Tools.error("invalid_arguments")


class LoopTests(unittest.TestCase):
    def test_live_run_preserves_required_candidates_within_reference_limit(self):
        class TwoSearches(StandIn):
            def call(self, name, args, deadline):
                start = 1 if args["query"] == "first" else 11
                return {
                    "ok": True,
                    "data": {"hits": [{"issue": n, "ref": f"issue#{n}"} for n in range(start, start + 10)]},
                }

        self.tools = TwoSearches()
        candidates = [{"issue": n, "evidence": f"issue#{n}"} for n in (19, 20)]
        result, client = self.run_agent(
            [
                call("search_issues", {"query": "first", "as_of": NOW, "limit": 10}),
                call("search_issues", {"query": "second", "as_of": NOW, "limit": 10}),
                call(
                    "finish",
                    finish(duplicates=candidates, evidence_refs=[f"issue#{n}" for n in range(1, 17)]),
                ),
            ]
        )
        self.assertTrue(FINISH_VALIDATOR.is_valid({"as_of": NOW, **result["answer"]}))
        self.assertEqual(result["answer"]["duplicates"], candidates)
        self.assertEqual(
            result["answer"]["evidence_refs"], ["issue#19", "issue#20", *[f"issue#{n}" for n in range(1, 15)]]
        )
        self.assertEqual(
            (len(client.payloads), result["ungrounded"], result["self_check_retries"]), (3, 0, 0)
        )

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.tools = StandIn()

    def run_agent(self, sequence, **settings):
        client = MockClient(sequence)
        runner = Runner(CONFIG["model"], client, {**CONFIG["runner"], **settings}, self.cache)
        answer = runner.run("test", self.tools, {"title": "a title", "body": "example issue text"})
        return answer, client

    def test_self_check_filters_wrong_owner_and_retries_once(self):
        wrong = {"issue": 7, "evidence": "issue#6"}
        right = {"issue": 6, "evidence": "issue#6"}
        res, _ = self.run_agent(
            [
                call("search_issues", {"as_of": NOW, "query": "abc"}),
                call("finish", finish(label="duplicate", duplicates=[wrong])),
                call("finish", finish(label="duplicate", duplicates=[right, wrong])),
            ]
        )
        self.assertEqual(res["self_check_retries"], 1)
        self.assertEqual(res["ungrounded"], 2)
        self.assertEqual(res["answer"]["duplicates"], [right])
        self.assertEqual(res["answer"]["evidence_refs"], ["issue#6"])
        self.assertFalse(res["budget_exhausted"])

    def test_filters_invalid_lines_and_does_not_accept_issue_ref_as_a_file(self):
        args = finish(
            files=[
                {"path": "src/a.py", "evidence": "src/a.py:50-51"},
                {"path": "src/a.py", "evidence": "issue#9"},
            ],
            evidence_refs=["issue#77"],
        )
        answer, problems, drop = check_finish(
            args, {"src/a.py:1-2": (None, "src/a.py"), "issue#9": (9, None)}, NOW
        )
        self.assertEqual((answer["files"], answer["evidence_refs"], drop), ([], [], 3))
        self.assertTrue(problems)

    def test_bounds_force_finish_and_reject_bad_arguments(self):
        res, client = self.run_agent(
            [call("read_file", {"script": "no"}), call("finish", finish())], max_steps=2
        )
        self.assertTrue(res["budget_exhausted"])
        self.assertEqual(res["trace"][0]["tools"][0]["error"], "invalid_arguments")
        self.assertEqual(client.payloads[1]["tool_choice"]["function"]["name"], "finish")
        self.assertEqual(len(res["trace"]), 2)
        self.assertNotIn("example issue text", json.dumps(res["trace"]))

    def test_no_paid_call_when_time_or_token_reserve_is_gone(self):
        for budget in ({"wall_seconds": 0}, {"token_budget": 10}):
            res, client = self.run_agent([], **budget)
            self.assertTrue(res["budget_exhausted"])
            self.assertFalse(client.payloads)
            self.assertTrue(res["answer"]["needs_info"])

    def test_replay_uses_same_content_even_if_tool_is_unavailable(self):
        actions = [call("search_issues", {"as_of": NOW, "query": "abc"}), call("finish", finish())]
        first, _ = self.run_agent(actions)
        second, _ = self.run_agent(actions)
        self.assertEqual(self.tools.times, 1)
        self.assertEqual(
            first["trace"][0]["tools"][0]["result_sha256"], second["trace"][0]["tools"][0]["result_sha256"]
        )


class BillingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.payload = {
            "model": CONFIG["model"]["api_model"],
            "messages": [{"role": "user", "content": "example"}],
            "max_tokens": 200,
        }

    def new_client(self, send):
        client = Bailian(CONFIG, self.path, "test-only", send)
        self.addCleanup(client.close)
        return client

    def reply(self, payload, timeout):
        return {
            "id": "test",
            "model": payload["model"],
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "reasoning_content": "hidden placeholder",
                        "tool_calls": call("finish", finish()),
                    },
                }
            ],
            "usage": {"prompt_tokens": 25, "completion_tokens": 20},
        }

    def test_restart_reuses_exact_response_and_global_spending(self):
        client = self.new_client(self.reply)
        original = client.call("x", 1, self.payload, 5)
        second = self.new_client(lambda *args: self.fail("paid twice"))
        self.assertEqual(second.call("x", 1, self.payload, 5), original)
        with self.assertRaises(ReconciliationRequired):
            second.call("x", 1, {**self.payload, "max_tokens": 150}, 5)
        self.assertGreater(ledger_total(client.db), 0)
        stored = client.db.execute("SELECT result_json FROM agent_calls").fetchone()[0]
        self.assertNotIn("hidden placeholder", stored)
        client.db.execute("CREATE TABLE bailian_probes(state TEXT,cny_ceiling REAL)")
        client.db.execute("INSERT INTO bailian_probes VALUES ('done',300)")
        client.db.commit()
        with self.assertRaises(BudgetLimit):
            client.call("new", 1, self.payload, 5)

    def test_snapshot_change_stops_and_never_accepts_changed_result(self):
        client = self.new_client(lambda p, t: {**self.reply(p, t), "model": "changed"})
        with self.assertRaises(ModelChanged):
            client.call("x", 1, self.payload, 5)
        with self.assertRaises(ReconciliationRequired):
            client.call("next", 1, self.payload, 5)
        self.assertEqual(
            client.db.execute("SELECT state,result_json FROM agent_calls").fetchone(), ("model_changed", None)
        )

    def test_concurrent_requests_share_reservations_and_never_double_charge(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        barrier = Barrier(2)

        def together(payload, timeout):
            barrier.wait(timeout=4)
            return self.reply(payload, timeout)

        client = self.new_client(together)
        with ThreadPoolExecutor(2) as workers:
            futures = [workers.submit(client.call, name, 1, self.payload, 5) for name in ("a", "b")]
            results = [f.result() for f in futures]
        self.assertAlmostEqual(ledger_total(client.db), sum(r["cny_ceiling"] for r in results))
        self.assertEqual(
            client.db.execute("SELECT count(*) FROM agent_calls WHERE state='done'").fetchone()[0], 2
        )

    def test_incremental_bound_reuses_the_metered_prefix(self):
        from m3_agent import incremental_bound
        from m3_bailian import input_bound

        payload = {
            **self.payload,
            "messages": [{"role": "user", "content": "z" * 9000}, {"role": "tool", "content": "new"}],
        }
        bound = incremental_bound(payload, (1, 2100))
        self.assertGreater(bound, 2100)
        self.assertLess(bound, 3000)
        self.assertEqual(incremental_bound(payload, None), input_bound(payload))
