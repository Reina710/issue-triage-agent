from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m1_probe import load
from m3_bailian import ledger_total
from pilot_compat import outside_function, verify_sources
from study_transport import StudyBailian, UnavailableResponse
from transport_accounting import archive_timeout


class TransportAccounting(TestCase):
    def test_transferred_reservation_stays_in_project_total(self):
        config = load(ROOT / "configs/experiment.json")
        with TemporaryDirectory() as temp:
            client = StudyBailian(config, Path(temp), "mock", send=Mock(side_effect=TimeoutError()))
            try:
                with self.assertRaises(UnavailableResponse) as unavailable:
                    client.call("run", 1, {"messages": [], "max_tokens": 50}, 1)
                spent = ledger_total(client.db)
                self.assertGreater(spent, 0)
                self.assertEqual(client.db.execute("SELECT count(*) FROM agent_calls").fetchone(), (0,))
                self.assertAlmostEqual(
                    client.db.execute("SELECT cny_ceiling FROM transport_costs").fetchone()[0], spent
                )
                with self.assertRaises(ValueError):
                    archive_timeout(client.db, "run", 1, "second transfer")
                self.assertEqual(ledger_total(client.db), spent)
                fallback = client.abstention("run", monotonic(), unavailable.exception)
                self.assertEqual(
                    (fallback["rounds"], fallback["cny_ceiling"], fallback["answer"]["needs_info"]),
                    (0, 0, True),
                )
                client.send.assert_called_once()
            finally:
                client.close()

    def test_compatibility_rejects_changed_scientific_source(self):
        self.assertEqual(
            outside_function("def budget(): return 1\nx=0", "budget"),
            outside_function("def budget(): return 2\nx=0", "budget"),
        )
        self.assertNotEqual(
            outside_function("def budget(): return 1\nx=0", "budget"),
            outside_function("def budget(): return 1\nx=1", "budget"),
        )
        for name in ("m3_agent.py", "m1_probe.py"):
            with self.assertRaises(ValueError):
                verify_sources(ROOT, {"contract": {"sources": {name: "old"}}}, {name: "unreviewed"})
