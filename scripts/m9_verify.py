"""Recompute receipt totals and verify tool evidence for a completed local dry-run rehearsal."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote

from m3_agent import FINISH_VALIDATOR, evidence_from
from pilot_billing import measured_cny
from study_engine import ROOT


def ro(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def verify(folder, ledger):
    model = json.loads((ROOT / "configs/experiment.json").read_bytes())["model"]
    rows = []
    with ro(folder / "queue.sqlite") as db, ro(ledger / "model-ledger.sqlite") as billing:
        if db.execute("SELECT count(*) FROM publications").fetchone()[0]:
            raise ValueError("This rehearsal should only have local output.")
        for key, repo, issue, when, blob, status, mode in db.execute(
            "SELECT id,repo,issue,created,result,state,intake_mode FROM jobs ORDER BY id"
        ):
            if status != "done" or mode != "dry_run":
                raise ValueError("An unfinished or enabled publication was included.")
            result = json.loads(blob)
            if result["source"] != "historical_rehearsal" or not FINISH_VALIDATOR.is_valid(
                {"as_of": when, **result["answer"]}
            ):
                raise ValueError("Invalid historical rehearsal result.")
            fees = db.execute(
                "SELECT run,turn,actual,ceiling FROM fees WHERE job=? ORDER BY run,turn", (key,)
            ).fetchall()
            runs = {f[0] for f in fees}
            if len(runs) != 1 or len(fees) != len(result["steps"]):
                raise ValueError("Expected one receipted model call for each rehearsal step.")
            tokens = 0
            for run, turn, actual, bound in fees:
                item = billing.execute(
                    "SELECT state,usage_json FROM agent_calls WHERE run=? AND turn=?", (run, turn)
                ).fetchone()
                if not item or item[0] != "done" or actual is None or actual > bound:
                    raise ValueError("Unsettled rehearsal request.")
                usage = json.loads(item[1])
                tokens += usage["prompt_tokens"] + usage["completion_tokens"]
                if round(measured_cny(usage, model) * 10**9) != actual:
                    raise ValueError("Dashboard and provider receipts disagree.")
            if tokens != result["tokens"]:
                raise ValueError("Trace token total differs from provider receipts.")
            pointers = folder / "replay/calls" / sha256(next(iter(runs)).encode()).hexdigest()
            links = {}
            objects = 0
            for f in pointers.iterdir():
                digest = f.read_text(encoding="ascii")
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("Invalid replay pointer.")
                b = (folder / "replay/objects" / digest).read_bytes()
                if sha256(b).hexdigest() != digest:
                    raise ValueError("Changed evidence.")
                data = json.loads(b)
                objects += 1
                if not data.get("ok"):
                    continue
                if (data["repo"], data["as_of"]) != (repo, when):
                    raise ValueError("Evidence scope changed.")
                for ref, (num, path) in evidence_from(data).items():
                    if num:
                        links[ref] = f"https://github.com/{repo}/issues/{num}"
                    elif path:
                        match = re.fullmatch(re.escape(path) + r":(\d+)-(\d+)", ref)
                        commit = data["data"].get("commit", "")
                        if match and re.fullmatch(r"[0-9a-f]{40}", commit):
                            links[ref] = (
                                f"https://github.com/{repo}/blob/{commit}/{quote(path, safe='/')}#L{match[1]}-L{match[2]}"
                            )
            expected = list(dict.fromkeys(links[r] for r in result["answer"]["evidence_refs"]))
            if expected != result["links"]:
                raise ValueError("Evidence links differ.")
            rows.append(
                {
                    "issue": f"{repo}#{issue}",
                    "label": result["answer"]["label"],
                    "calls": len(fees),
                    "tokens": tokens,
                    "verified_tool_objects": objects,
                    "evidence_links": len(expected),
                    "before_coupon_cny": sum(f[2] for f in fees) / 1e9,
                }
            )
    if not rows:
        raise ValueError("The rehearsal has no completed jobs.")
    return {
        "source": "signed loopback replay of historical development issues",
        "mode": "dry_run",
        "issues": rows,
        "confirmed_calls": sum(r["calls"] for r in rows),
        "before_coupon_cny": round(sum(r["before_coupon_cny"] for r in rows), 9),
        "github_writes": 0,
        "live_installations_observed": 0,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", type=Path, required=True)
    p.add_argument("--ledger-dir", type=Path, required=True)
    p.add_argument("--compare", type=Path)
    args = p.parse_args()
    result = verify(args.data_dir, args.ledger_dir)
    if args.compare and result != json.loads(args.compare.read_bytes()):
        raise ValueError("Published rehearsal summary differs.")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
