import contextlib
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import m1_probe
from model_identity import ModelChanged, verify_model_window


CONFIG = json.loads((ROOT / "configs/experiment.json").read_text(encoding="utf-8"))
MODEL = CONFIG["model"]


class BailianTests(unittest.TestCase):
    def test_prices_use_one_tier_for_the_entire_request(self):
        for tokens, input_rate, output_rate in (
            (32_000, 0.2, 0.8), (32_001, 0.6, 2.4),
            (256_000, 0.6, 2.4), (256_001, 1.2, 4.8),
        ):
            with self.subTest(tokens=tokens):
                self.assertAlmostEqual(
                    m1_probe.cost_ceiling(MODEL, tokens, 100),
                    (tokens * input_rate + 100 * output_rate) / 1_000_000,
                )

    def test_rolling_model_or_premature_holdout_is_rejected(self):
        verify_model_window(CONFIG)
        changed = deepcopy(CONFIG)
        changed["model"]["api_model"] = "qwen3.7-flash"
        with self.assertRaises(ModelChanged):
            verify_model_window(changed)
        changed = deepcopy(CONFIG)
        changed["data"]["heldout_from"] = "2026-07-21T23:59:59Z"
        with self.assertRaises(ValueError):
            verify_model_window(changed)

    def test_request_uses_a_dated_model_and_the_beijing_compatible_endpoint(self):
        with patch.dict(os.environ, {"DASHSCOPE_WORKSPACE_ID": ""}):
            self.assertEqual(
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                m1_probe.chat_endpoint(MODEL),
            )
        with patch.dict(os.environ, {"DASHSCOPE_WORKSPACE_ID": "llm-unit"}):
            endpoint = m1_probe.chat_endpoint(MODEL)
        with patch.object(m1_probe, "urlopen", return_value=io.BytesIO(b"{}")) as send:
            m1_probe.complete(MODEL, endpoint, "unit-test", "example title")
        req = send.call_args.args[0]
        self.assertEqual("https://llm-unit.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
                         req.full_url)
        payload = json.loads(req.data)
        self.assertEqual("qwen3.7-flash-2026-07-15", payload["model"])
        self.assertFalse(payload["enable_thinking"])
        self.assertEqual({"type": "json_object"}, payload["response_format"])
        self.assertEqual("example title", json.loads(payload["messages"][1]["content"]))


class ProbeRunTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "private"
        self.repo = CONFIG["repositories"]["main"][0]
        (self.root / "configs").mkdir()
        (self.root / "docs").mkdir()
        (self.data / "manifests").mkdir(parents=True)
        (self.data / "records").mkdir()
        self.write_config(CONFIG["budget"]["IA_BUDGET_CNY"])
        empty = {"label": [], "files": [], "duplicate": []}
        groups = {
            "dev_probe": [f"{self.repo}#1"], "time_probe": [f"{self.repo}#2"],
            "heldout_time": {self.repo: empty}, "heldout_repo": empty,
        }
        digests = {}
        for name, value in groups.items():
            contents = json.dumps(value).encode()
            (self.data / "manifests" / f"{name}.json").write_bytes(contents)
            digests[name] = sha256(contents).hexdigest()
        (self.root / "docs/m1-sha256.json").write_text(json.dumps(digests))
        record = {"repo": self.repo, "initial_title": None, "unchanged_body": True, "files_gold": []}
        for name, number in (("dev", 1), (self.repo.replace("/", "_"), 2)):
            (self.data / "records" / f"{name}.json").write_text(
                json.dumps([{**record, "number": number, "node_id": str(number)}])
            )
        other = CONFIG["repositories"]["main"][1].replace("/", "_")
        (self.data / "records" / f"{other}.json").write_text("[]")
        self.db = sqlite3.connect(self.data / "model-ledger.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE contamination (group_name TEXT, issue TEXT, state TEXT, cny_ceiling REAL)")
        self.db.execute("INSERT INTO contamination VALUES ('dev_probe', ?, 'done', 1.5)", (f"{self.repo}#1",))
        self.db.commit()

    def write_config(self, budget):
        config = deepcopy(CONFIG)
        config["budget"]["IA_BUDGET_CNY"] = budget
        (self.root / "configs/experiment.json").write_text(json.dumps(config))

    def run_probes(self, send):
        with (
            patch.object(m1_probe, "ROOT", self.root),
            patch.object(m1_probe, "GitHub") as github,
            patch.dict(os.environ, {"DASHSCOPE_API_KEY": "unit-test", "DASHSCOPE_WORKSPACE_ID": ""}),
            patch.object(sys, "argv", ["probe", "--data-dir", str(self.data)]),
            patch.object(m1_probe, "complete", side_effect=send) as complete,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            github.return_value.graphql.side_effect = lambda query, ids: {
                "nodes": [{"id": i, "title": "title " + i, "body": "body", "lastEditedAt": None} for i in ids]
            }
            m1_probe.main()
            return json.loads(output.getvalue()), complete.call_count

    @staticmethod
    def reply(model, endpoint, secret, title):
        return {
            "id": "unit-" + title, "model": model["api_model"], "system_fingerprint": None,
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 8},
        }

    def test_legacy_spend_counts_without_importing_legacy_scores(self):
        self.write_config(2)
        with self.assertRaisesRegex(RuntimeError, "budget|IA_BUDGET_CNY"):
            self.run_probes(self.fail)
        self.write_config(300)
        report, count = self.run_probes(self.reply)
        self.assertEqual(2, count)
        self.assertEqual(1, report["dev_probe"]["n"])
        self.assertEqual(1, report["time_probe"]["n"])
        self.assertEqual(0, self.run_probes(self.fail)[1])
        self.assertEqual(2, self.db.execute("SELECT COUNT(request_id) FROM bailian_probes").fetchone()[0])

    def test_snapshot_drift_quarantines_the_reply_and_stops_resumption(self):
        def changed(*args):
            return {**self.reply(*args), "model": "qwen3.7-flash"}
        with self.assertRaises(ModelChanged):
            self.run_probes(changed)
        self.assertEqual(
            ("model_changed", None),
            self.db.execute("SELECT state, scores FROM bailian_probes").fetchone(),
        )
        with self.assertRaisesRegex(RuntimeError, "unresolved"):
            self.run_probes(self.fail)

    def test_key_rejection_can_be_retried_without_a_stale_reservation(self):
        error = HTTPError(MODEL["base_url"], 401, "Unauthorized", {}, None)
        with self.assertRaises(HTTPError):
            self.run_probes(error)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM bailian_probes").fetchone()[0])
        self.assertEqual(2, self.run_probes(self.reply)[1])

    def read_offline_report(self):
        with (
            patch.object(m1_probe, "ROOT", self.root),
            patch.dict(os.environ, {}, clear=True),
            patch.object(m1_probe, "GitHub", side_effect=AssertionError("unexpected GitHub access")),
            patch.object(m1_probe, "complete", side_effect=AssertionError("unexpected model call")),
            patch.object(sys, "argv", ["probe", "--data-dir", str(self.data), "--report-only"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            m1_probe.main()
            return json.loads(output.getvalue())

    def test_offline_report_reproduces_usage_and_retains_uncertainty_for_zero_hits(self):
        report, _ = self.run_probes(self.reply)
        self.assertEqual(self.read_offline_report(), report)
        for result in report.values():
            self.assertEqual((result["prompt_tokens"], result["completion_tokens"]), (100, 8))
            self.assertEqual(result["any_hits"], 0)
            self.assertEqual(result["issue_bootstrap_95"], [0, 0])
            self.assertGreater(result["wilson_95"][1], 0)

    def test_offline_report_refuses_incomplete_calls_or_a_different_snapshot(self):
        self.run_probes(self.reply)
        with self.db:
            self.db.execute("UPDATE bailian_probes SET state = 'reserved' WHERE group_name = 'time_probe'")
        with self.assertRaisesRegex(ValueError, "completed frozen probes"):
            self.read_offline_report()
        lock = self.data / "bailian-identity.json"
        lock.write_text(json.dumps({**json.loads(lock.read_text()), "snapshot": "different"}))
        with self.assertRaises(ModelChanged):
            self.read_offline_report()
