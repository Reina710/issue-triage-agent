"""Exercise the formal entry point against invented histories and a deterministic local provider."""

import json
from pathlib import Path
import sqlite3
from contextlib import closing
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import final_eval
import m6_report
from m1_github import write_json
from m1_probe import load
from m3_agent import conservative
from m3_pilot import checksum
from study_transport import StudyBailian
from study_io import stable_io


class TinyEncoder:
    def __init__(self, folder):
        pass

    def vectors(self, texts, deadline=None):
        return np.ones((len(texts), 1), dtype="float32")

    def close(self):
        pass


class OfflineFormalMeasurement(TestCase):
    def test_open_run_verify_report_without_external_requests(self):
        cfg = load(ROOT / "configs/experiment.json")
        mains = cfg["repositories"]["main"]
        cross = cfg["repositories"]["heldout_repo"]
        repos = [*mains, cross]
        day = "2026-11-05T00:00:00Z"
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            public = base / "project"
            m1 = base / "m1"
            write_json(public / "configs/experiment.json", cfg)
            write_json(
                public / "configs/label_map/selected.json", load(ROOT / "configs/label_map/selected.json")
            )
            sets = {}
            paths = {}
            for repo in repos:
                slug = repo.replace("/", "_")
                key = repo + "#2"
                sets[repo] = {
                    "label": [key],
                    "files": [key],
                    "duplicate": [{"positive": key, "negative": None}],
                }
                write_json(
                    m1 / "records" / (slug + ".json"),
                    [
                        {
                            "number": 2,
                            "created_at": day,
                            "label_gold": "bug",
                            "duplicate_gold": 1,
                            "duplicate_ambiguous": False,
                            "files_gold": ["src/a.py"],
                        }
                    ],
                )
                hist = base / "m2/histories" / (slug + ".jsonl")
                hist.parent.mkdir(parents=True, exist_ok=True)
                earlier = "2025-01-01T00:00:00Z"
                hist.write_text(
                    "".join(
                        json.dumps(
                            {
                                "number": n,
                                "created": date,
                                "titles": [[date, "Example"]],
                                "body_since": date,
                                "body": "Example",
                                "changes": [],
                                "comments": [],
                                "more_comments": False,
                            }
                        )
                        + "\n"
                        for n, date in ((1, earlier), (2, day))
                    ),
                    encoding="utf8",
                )
                activity = base / "activity" / (slug + ".json")
                write_json(activity, {"events": []})
                paths[repo] = (hist, activity, base / "no-mirror")
            write_json(m1 / "manifests/heldout_time.json", {r: sets[r] for r in mains})
            write_json(m1 / "manifests/heldout_repo.json", sets[cross])
            write_json(m1 / "manifests/time_probe.json", [f"{mains[0]}#{n}" for n in range(100, 150)])
            write_json(m1 / "manifests/dev.json", [])
            with closing(sqlite3.connect(m1 / "model-ledger.sqlite")) as db:
                db.execute("create table bailian_probes (state text,usage_json text,cny_ceiling real)")
            reg = {
                "manifests": {
                    n: checksum(m1 / "manifests" / (n + ".json")) for n in ("heldout_time", "heldout_repo")
                },
                "budget_cny": 20,
                "cross_label": {"minimum_dev_ratio": 0.9},
                "model": cfg["model"],
                "descriptive_only": {r: ["files", "label", "duplicate"] for r in repos},
                "seed_history_sha256": {r: checksum(paths[r][0]) for r in mains},
            }

            def reply(payload, timeout):
                as_of = json.loads(payload["messages"][1]["content"])["as_of"]
                answer = {"as_of": as_of, **conservative()}
                return {
                    "id": "local-response",
                    "model": cfg["model"]["api_model"],
                    "usage": {
                        "prompt_tokens": 50,
                        "completion_tokens": 25,
                        "prompt_tokens_details": {"cached_tokens": 0},
                    },
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "local-call",
                                        "function": {"name": "finish", "arguments": json.dumps(answer)},
                                    }
                                ]
                            },
                        }
                    ],
                }

            folder = base / "formal"
            with (
                stable_io(),
                patch.object(final_eval, "ROOT", public),
                patch.object(m6_report, "ROOT", public),
                patch.object(final_eval, "Encoder", TinyEncoder),
                patch.object(final_eval, "GitHub"),
                patch.object(
                    final_eval, "data_for", side_effect=lambda github_repo, *args: paths[github_repo]
                ),
                patch.object(
                    final_eval,
                    "StudyBailian",
                    side_effect=lambda config, root, key: StudyBailian(config, root, key, send=reply),
                ),
            ):
                final_eval.evaluate(
                    SimpleNamespace(m1_dir=m1, m2_dir=base / "m2", workers=2, resume_reason=None),
                    folder,
                    "local-test",
                    reg,
                    "fake-prereg",
                )
            result = load(public / "docs/m6-results.json")
            self.assertEqual(result["verification"]["counts"]["predictions"], 12)
            self.assertEqual(result["verification"]["counts"]["confirmed_model_calls"], 9)
            self.assertEqual(
                result["cohorts"]["heldout_time"]["methods"]["B2"]["duplicate_recall_at_5"]["hits"], 2
            )
            self.assertEqual(
                result["cohorts"]["heldout_repo"]["methods"]["B2"]["duplicate_recall_at_5"]["n"], 1
            )
            log = [
                json.loads(s)["event"] for s in (public / "docs/heldout_log.jsonl").read_text().splitlines()
            ]
            self.assertEqual(log.count("open"), 1)
            self.assertEqual(log[-1], "complete")
            self.assertGreater((public / "docs/m6-cost-quality.png").stat().st_size, 1000)
