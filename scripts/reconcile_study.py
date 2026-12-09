"""Record conservative outputs for specified unacknowledged calls from a stopped study."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from m1_probe import load
from m2_tools import canonical
from m3_agent import Replay, conservative
from m3_bailian import ledger_total
from transport_accounting import archive_timeout


def reconcile(db, folder, namespace, run, turn, reason):
    prefix = namespace + "/"
    if not run.startswith(prefix):
        raise ValueError("The reservation belongs to a different study.")
    variant, key = run[len(prefix) :].split("/", 1)
    out = folder / variant / (key.replace("/", "_") + ".json")
    if out.exists():
        result = load(out)
        if result.get("billed_run") != run or result.get("case_status") != "transport_abstention":
            raise ValueError("An existing measured prediction cannot be replaced.")
        return
    pending = db.execute("SELECT state FROM agent_calls WHERE run=? AND turn=?", (run, turn)).fetchone()
    if pending:
        amount = ledger_total(db)
        archive_timeout(db, run, turn, reason)
        if abs(ledger_total(db) - amount) > 1e-8:
            raise ValueError("Transport reservation changed the experiment's gross ceiling.")
    elif not db.execute(
        "SELECT 1 FROM transport_costs WHERE run=? AND turn=? AND reason=?", (run, turn, reason)
    ).fetchone():
        raise ValueError("Missing documented interrupted attempt.")
    completed = db.execute(
        "SELECT state,usage_json,cny_ceiling,elapsed FROM agent_calls WHERE run=? ORDER BY turn", (run,)
    ).fetchall()
    if any(state != "done" for state, *_ in completed) or len(completed) != turn - 1:
        raise ValueError("The confirmed prefix is incomplete.")
    usage = [json.loads(row[1]) for row in completed]
    result = {
        "study_run": run,
        "billed_run": run,
        "case_status": "transport_abstention",
        "transport_error": reason,
        "answer": conservative(),
        "rounds": len(usage),
        "trace": [],
        "prior_tool_count_available": False,
        "tokens": sum(u["prompt_tokens"] + u["completion_tokens"] for u in usage),
        "ungrounded": 0,
        "cny_ceiling": round(sum(r[2] for r in completed), 9),
        "budget_exhausted": False,
        "elapsed_seconds": None,
        "elapsed_confirmed_lower_bound_seconds": round(sum(r[3] for r in completed), 3),
    }
    Replay.write(out, canonical(result))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("study-dir", "m1-dir"):
        p.add_argument("--" + n, type=Path, required=True)
    p.add_argument("--case-turn", action="append", required=True, help="method/repository#number@turn")
    p.add_argument("--reason", required=True)
    a = p.parse_args()
    namespace = load(a.study_dir / "run-contract.json")["hash"]
    with closing(sqlite3.connect(a.m1_dir / "model-ledger.sqlite")) as db:
        for item in a.case_turn:
            case, turn = item.rsplit("@", 1)
            reconcile(db, a.study_dir, namespace, namespace + "/" + case, int(turn), a.reason)
    print("Reconciled", len(a.case_turn), "explicitly selected interrupted cases.")


if __name__ == "__main__":
    main()
