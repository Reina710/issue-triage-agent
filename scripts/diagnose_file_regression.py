"""Explain M6/M8 changes using saved decisions, verified historical objects and final call receipts."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_agent import tool_arguments
from m8_data import read_rows
from m8_protocol import reference_digest
from m8_reference import case_path
from m9_verify import ro
from study_engine import ROOT
from study_report import at_deadline, deadline
from triage_candidates import verified_actions


def explain(folder, row, db):
    key, when = row["id"], row["as_of"]
    raw = at_deadline(load(case_path(folder, "Agent", key)), deadline())
    gold = set(row["files_gold"])
    actions = verified_actions(raw, folder / "replay", key.split("#")[0], when)
    observed = {
        item.get("path") for name, data in actions if name in {"read_file", "search_code"}
        for item in data.get("hits", [data])
    }
    turn = raw["trace"][-1]
    final = turn["tools"][0]
    receipt = db.execute("SELECT state,result_json FROM agent_calls WHERE run=? AND turn=?",
                         (raw["billed_run"], turn["step"])).fetchone()
    if not receipt or receipt[0] != "done" or final["name"] != "finish":
        raise ValueError("Missing archived final decision.")
    call = json.loads(receipt[1])["calls"][0]["function"]
    if call["name"] != "finish" or sha256(canonical(call["arguments"])).hexdigest() != final["args_sha256"]:
        raise ValueError("The saved finish and its receipt differ.")
    payload = tool_arguments(call["arguments"])
    fields = payload.get("files") if isinstance(payload, dict) else None
    submitted = [v.get("path") for v in fields if isinstance(v, dict)] if isinstance(fields, list) else []
    selected = [v["path"] for v in raw["answer"]["files"][:5]]
    return {
        "hit": bool(gold.intersection(selected)), "gold_seen_in_tool_results": bool(gold & observed),
        "code_tool_calls": sum(a["name"] in {"read_file", "search_code"} for t in raw["trace"] for a in t["tools"]),
        "final_file_field": "list" if isinstance(fields, list) else "missing_or_invalid",
        "submitted_file_count": len(submitted), "submitted_gold": bool(gold.intersection(submitted)),
        "final_reason": turn.get("force_reason"), "ungrounded_removed": raw["ungrounded"],
    }


def diagnose(m1, m6, m8):
    gold = m8 / "time-gold.jsonl"
    if sha256(gold.read_bytes()).hexdigest() != load(m8 / "time-manifest.json")["time_keys_sha256"]:
        raise ValueError("Time gold changed.")
    rows = read_rows(gold)
    after = m8 / "reference/time"
    if reference_digest(after, [r["id"] for r in rows]) != load(ROOT / "docs/m8-results.json")["reference_decisions_sha256"]:
        raise ValueError("M8 decisions changed.")
    cases, paired = [], Counter()
    with ro(m1 / "model-ledger.sqlite") as db:
        for row in rows:
            if not row["files_gold"]:
                continue
            left, right = (explain(path, row, db) for path in (m6 / "runs", after))
            paired["both" if left["hit"] and right["hit"] else "old_only" if left["hit"] else
                   "new_only" if right["hit"] else "neither"] += 1
            cases.append({"issue": row["id"], "m6": left, "m8": right})
    return {"source": "archived time decisions only", "paired": dict(paired), "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("m1", "m6", "m8"):
        parser.add_argument("--" + name + "-dir", type=Path, required=True)
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--output", type=Path)
    output.add_argument("--check", type=Path)
    a = parser.parse_args()
    result = diagnose(a.m1_dir, a.m6_dir, a.m8_dir)
    if a.check:
        if load(a.check) != result:
            raise ValueError("Published regression audit differs.")
    else:
        write_json(a.output, result)
    print(result["paired"])


if __name__ == "__main__":
    main()
