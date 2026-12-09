import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import m3b_sandbox as sandbox


class FixtureGate(unittest.TestCase):
    def test_only_named_fixtures_and_unambiguous_reported_version(self):
        self.assertEqual(sandbox.issue_version("pydantic", "pydantic version: 2.12.4"), "2.12.4")
        for body in ("version missing", "pydantic version: 2.1.0\npydantic version: 2.3.0"):
            with self.assertRaises(ValueError):
                sandbox.issue_version("pydantic", body)
        with patch.object(sandbox, "docker", side_effect=AssertionError("unexpected Docker invocation")):
            with self.assertRaises(ValueError):
                sandbox.container({}, "some new code", 1)

    def test_gate_binds_issue_time_image_and_isolation_checks(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(sandbox, "container", return_value={"code": 0}) as runner,
        ):
            folder = Path(tmp)
            record = {
                "repo": "pydantic/pydantic",
                "as_of": "2026-01-02T00:00:00Z",
                "image": "fixed",
                "lock": "sealed",
            }
            (folder / "image.json").write_text(json.dumps(record))
            gate = {
                **record,
                "policy_sha256": sandbox.hashfile(Path(sandbox.__file__)),
                "checks": dict.fromkeys(
                    ["isolation", "process_limit", "memory_limit", "wall_time", "fixed_fixture"], True
                ),
            }
            (folder / "verified.json").write_text(json.dumps(gate))
            self.assertEqual(sandbox.run_verified(folder, record["repo"], record["as_of"]), {"code": 0})
            runner.reset_mock()
            for repo, stamp in (("vitejs/vite", record["as_of"]), (record["repo"], "2026-01-03T00:00:00Z")):
                with self.assertRaises(ValueError):
                    sandbox.run_verified(folder, repo, stamp)
            gate["checks"]["memory_limit"] = False
            (folder / "verified.json").write_text(json.dumps(gate))
            with self.assertRaises(ValueError):
                sandbox.run_verified(folder, record["repo"], record["as_of"])
            runner.assert_not_called()
