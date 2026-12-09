import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m1_probe import load
from m4_baselines import historical_vote, run_baseline
from test_m3_agent import CONFIG, NOW, MockClient, call, finish


class Baselines(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tools = SimpleNamespace(
            as_of=NOW, repository=SimpleNamespace(repo="pydantic/pydantic"), call=self.tool
        )
        self.names = []
        self.mapping = load(ROOT / "configs/label_map/selected.json")["repositories"]["pydantic/pydantic"]

    def tool(self, name, args, deadline):
        self.names.append(name)
        hits = [{"issue": 1, "ref": "issue#1", "labels": ["bug V2"]}] if name == "search_issues" else []
        return {"ok": True, "data": {"hits": hits}}

    def baseline(self, kind, client):
        return run_baseline(
            kind,
            kind,
            {"title": "UNIQUE_TITLE", "body": "only the body"},
            self.tools,
            CONFIG["model"],
            client,
            CONFIG["runner"],
            Path(self.temp.name),
            self.mapping,
        )

    def test_body_only_single_call_keeps_unverified_predictions_visible(self):
        client = MockClient([call("finish", finish(duplicates=[{"issue": 4, "evidence": "guessed"}]))])
        r = self.baseline("B0", client)
        self.assertEqual((len(client.payloads), self.names), (1, []))
        self.assertNotIn("UNIQUE_TITLE", str(client.payloads))
        self.assertEqual(r["answer"]["duplicates"][0]["issue"], 4)
        self.assertEqual(r["evidence_mode"], "body_only")

    def test_fixed_order_and_exactly_one_model_summary(self):
        client = MockClient([call("finish", finish(duplicates=[{"issue": 8, "evidence": "issue#1"}]))])
        r = self.baseline("B1", client)
        self.assertEqual(self.names, ["search_issues", "search_code", "search_docs"])
        self.assertEqual((len(client.payloads), r["ungrounded"], r["answer"]["duplicates"]), (1, 1, []))

    def test_retrieval_baseline_has_no_model_and_reports_tied_votes(self):
        r = self.baseline("B2", None)
        self.assertEqual((r["rounds"], r["cny_ceiling"], r["answer"]["label"]), (0, 0, "bug"))
        self.assertEqual(
            historical_vote([{"labels": ["bug V2"]}, {"labels": ["documentation"]}], self.mapping)[0], None
        )
