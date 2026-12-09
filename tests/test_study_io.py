from pathlib import Path
from hashlib import sha256
import socket
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m3_agent import Replay
from m3_bailian import Bailian, ledger_total
from m1_probe import load
from reconcile_study import reconcile
from study_io import publish, resolve_then_request
from study_report import at_deadline


class CorrelatedHostFailures(TestCase):
    def test_concurrent_publication_preserves_existing_bytes(self):
        with TemporaryDirectory() as temp:
            raw = b"same bytes"
            path = Path(temp) / "objects" / sha256(raw).hexdigest()
            publish(Replay.write, path, raw)
            publish(Mock(side_effect=AssertionError("existing file should stay in place")), path, raw)
            with self.assertRaises(ValueError):
                publish(Replay.write, path, b"different bytes")

    def test_only_preconnection_name_resolution_is_retried(self):
        fail = URLError(socket.gaierror(11001, "temporary DNS"))
        first = Mock(side_effect=[fail, {"ok": True}])
        with patch("study_io.sleep"):
            self.assertEqual(resolve_then_request(first, None, {}, 10), {"ok": True})
            self.assertEqual(first.call_count, 2)
            other = Mock(side_effect=TimeoutError())
            with self.assertRaises(TimeoutError):
                resolve_then_request(other, None, {}, 10)
            other.assert_called_once()

    def test_interrupted_ledger_settlement_is_idempotent_and_keeps_unknown_time(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            client = Bailian(load(ROOT / "configs/experiment.json"), folder, "mock")
            db = client.db
            try:
                db.execute(
                    "INSERT INTO agent_calls(run,turn,payload_sha,state,cny_ceiling) VALUES ('ns/B0/a/b#3',1,'hash','reserved',.01)"
                )
                db.commit()
                for _ in range(2):
                    reconcile(db, folder, "ns", "ns/B0/a/b#3", 1, "lost before acknowledgment")
                result = load(folder / "B0/a_b#3.json")
                self.assertEqual(at_deadline(result, 120), result)
                self.assertIsNone(result["elapsed_seconds"])
                self.assertAlmostEqual(ledger_total(db), 0.01)
                self.assertEqual(db.execute("SELECT count(*) FROM transport_costs").fetchone()[0], 1)
            finally:
                client.close()
