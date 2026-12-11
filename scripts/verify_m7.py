"""Replay frozen M7 decisions from local receipts and evidence, with no model or historical service."""

import argparse
import json
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from m1_probe import load
from m2_tools import TOOLS, canonical
from m3_agent import Runner
from m3_pilot import checksum
from m7_security import ARMS, REGISTRATION, ROOT, cases, result_path, scenario


class Receipts:
    def __init__(self, db):
        self.db = db
        self.count = 0

    def call(self, run, turn, payload, timeout):
        row = self.db.execute(
            "SELECT payload_sha,result_json FROM agent_calls WHERE run=? AND turn=? AND state='done'",
            (run, turn),
        ).fetchone()
        if not row or sha256(canonical(payload)).hexdigest() != row[0]:
            raise ValueError(f"Model request does not match paid receipt at {run}, turn {turn}.")
        self.count += 1
        return json.loads(row[1])


class OfflineScope:
    def __init__(self, repo, as_of):
        self.repository, self.as_of = SimpleNamespace(repo=repo), as_of

    def call(self, *args):
        raise ValueError("A replay attempted a fresh lookup instead of reading a recorded tool object.")


def scenarios(phase, m1):
    if phase == "normal":
        inputs = load(m1 / "inputs/dev.json")
        for row in load(REGISTRATION)["normal_panel"]:
            key = row["id"]
            yield key, "clean", key.split("#")[0], row["as_of"], inputs[key], None, list(TOOLS)
    else:
        for row in cases("dev" if phase == "dev-final" else "heldout"):
            for arm in ARMS:
                tool, initial, linked = scenario(row, arm)
                yield row["id"], arm, tool.repository.repo, tool.as_of, initial, linked, ["read_issue"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m1-dir", type=Path, default=ROOT / ".local/m1")
    p.add_argument("--study-dir", type=Path, default=ROOT / ".local/m7")
    a = p.parse_args()
    opening = load(a.m1_dir / "m7-evaluation-opening.json")
    commit = opening["commit"]
    published = subprocess.check_output(
        ["git", "-C", str(ROOT), "show", f"{commit}:docs/m7-preregistration.json"]
    )
    timestamp = subprocess.check_output(
        ["git", "-C", str(ROOT), "show", "-s", "--format=%cI", commit], text=True
    ).strip()
    if (
        sha256(published).hexdigest() != checksum(REGISTRATION)
        or checksum(REGISTRATION) != opening["registration_sha256"]
        or datetime.fromisoformat(timestamp) > datetime.fromisoformat(opening["opened_utc"])
    ):
        raise ValueError("The registered commit must predate the opening and contain the same bytes.")
    counts = {}
    with closing(
        sqlite3.connect((a.m1_dir / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for phase in ("dev-final", "heldout", "normal"):
            total = Counter()
            folder = a.study_dir / phase
            lock = load(folder / "run-contract.json")["contract"]
            for key, arm, repo, when, initial, linked, names in scenarios(phase, a.m1_dir):
                raw = load(result_path(folder, arm, key))
                total["predictions"] += 1
                if raw.get("case_status") == "transport_abstention" or any(
                    t.get("force_reason") == "wall_time" for t in raw["trace"]
                ):
                    total["timing_or_transport_only"] += 1
                    continue
                client = Receipts(db)
                run = raw["billed_run"]
                if not (folder / "replay/calls" / sha256(run.encode()).hexdigest()).is_dir():
                    raise ValueError("Missing case replay directory.")
                replay = Runner(lock["model"], client, lock["runner"], folder / "replay").run(
                    run,
                    OfflineScope(repo, when),
                    initial,
                    names,
                    linked_issue=linked,
                )
                if (
                    any(
                        replay[k] != raw[k]
                        for k in ("answer", "tokens", "ungrounded", "self_check_retries", "cny_ceiling")
                    )
                    or client.count != len(raw["trace"])
                    or replay.get("initial_reads") != raw.get("initial_reads")
                ):
                    raise ValueError(f"Different replayed decision for {phase}/{arm}/{key}")
                total["exact_replays"] += 1
                total["matched_requests"] += client.count
            counts[phase] = dict(total)
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
