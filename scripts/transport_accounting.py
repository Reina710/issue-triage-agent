"""Preserve the entire fee reservation for an interrupted transport attempt."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3


def archive_timeout(db, run, turn, reason):
    if not reason.strip():
        raise ValueError("Record how the transport failure was observed.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS transport_costs (
            run TEXT,turn INTEGER,attempt INTEGER,payload_sha TEXT NOT NULL,cny_ceiling REAL NOT NULL,
            observed_at TEXT NOT NULL,reason TEXT NOT NULL,PRIMARY KEY(run,turn,attempt))""")
        row = db.execute(
            "SELECT payload_sha,cny_ceiling FROM agent_calls WHERE run=? AND turn=? "
            "AND state='reserved' AND result_json IS NULL AND usage_json IS NULL AND request_id IS NULL",
            (run, turn),
        ).fetchone()
        if not row:
            raise ValueError("No unacknowledged reservation exists for that case and turn.")
        attempt = db.execute(
            "SELECT count(*)+1 FROM transport_costs WHERE run=? AND turn=?", (run, turn)
        ).fetchone()[0]
        db.execute(
            "INSERT INTO transport_costs VALUES (?,?,?,?,?,?,?)",
            (run, turn, attempt, row[0], row[1], datetime.now(timezone.utc).isoformat(), reason),
        )
        db.execute("DELETE FROM agent_calls WHERE run=? AND turn=? AND state='reserved'", (run, turn))
    return {"attempt": attempt, "unconfirmed_cny_ceiling": row[1], "payload_sha": row[0]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m1-dir", type=Path, required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--turn", type=int, required=True)
    p.add_argument("--reason", required=True)
    a = p.parse_args()
    with sqlite3.connect(a.m1_dir / "model-ledger.sqlite") as db:
        print(json.dumps(archive_timeout(db, a.run, a.turn, a.reason), indent=2))


if __name__ == "__main__":
    main()
