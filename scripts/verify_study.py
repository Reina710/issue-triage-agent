"""Independently check partition coverage, reference provenance, and ledger totals for every method."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from contextlib import closing

from m1_probe import load
from m1_github import write_json
from m3_agent import FINISH_VALIDATOR, check_finish, evidence_from
from delivery import bounded_evidence
from m5_dev_study import allowed_partitions
from study_engine import ABLATIONS, MAIN, ROOT
from study_report import at_deadline, bill


def verify_runs(folder, assignments, rows, m1, config, retest=None):
    counts = Counter()
    statuses = Counter()
    prediction_set = sha256()
    with closing(
        sqlite3.connect((m1 / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for method, keys in assignments.items():
            expected = {key.replace("/", "_") + ".json" for key in keys}
            if len(expected) != len(keys) or {p.name for p in (folder / method).glob("*.json")} != expected:
                raise ValueError(f"Unexpected prediction membership for {method}.")
            for key in keys:
                name = method + "/" + key.replace("/", "_") + ".json"
                data = (folder / name).read_bytes()
                prediction_set.update(name.encode() + b"\0" + sha256(data).digest())
                raw = json.loads(data)
                r = at_deadline(raw, config["runner"]["wall_seconds"])
                suffix = f"/{method}/{key}"
                if not r["study_run"].endswith(suffix) or (
                    not r.get("reused_pilot") and r["study_run"] != r["billed_run"]
                ):
                    raise ValueError("Prediction and ledger identity differ.")
                bill(db, config["model"], r)
                if r.get("reused_pilot") and (method != "Agent" or retest is None):
                    raise ValueError("Unexpected pilot reuse.")
                if r.get("reused_pilot"):
                    original = load(retest / "results" / (key.replace("/", "_") + ".json"))
                    if any(raw.get(k) != v for k, v in original.items()):
                        raise ValueError("Reused pilot prediction changed.")
                replay = (retest if r.get("reused_pilot") else folder) / "replay/objects"
                as_of = rows[key]["created_at"]
                answer = {"as_of": as_of, **r["answer"]}
                if (
                    not FINISH_VALIDATOR.is_valid(answer)
                    or r["tokens"] > config["runner"]["token_budget"]
                    or r["tokens"] < 0
                ):
                    raise ValueError("Invalid result schema or token allowance.")
                trace = r.get("trace", [])
                max_steps = (
                    int(method[5:]) if method in {"steps4", "steps12"} else config["runner"]["max_steps"]
                )
                if len(trace) > max_steps:
                    raise ValueError("Unexpected round count.")
                actions = list(r.get("tools", []))
                for event in trace:
                    if (
                        event["prompt_tokens"] > event["input_bound"]
                        or event["prompt_tokens"] + event["completion_tokens"]
                        > event["tokens_remaining_before"]
                    ):
                        raise ValueError("A measured call exceeded its frozen planning bound.")
                    actions.extend(event["tools"])
                refs = {}
                for action in actions:
                    if "result_sha256" not in action:
                        continue
                    digest = action["result_sha256"]
                    evidence_bytes = (replay / digest).read_bytes()
                    if sha256(evidence_bytes).hexdigest() != digest:
                        raise ValueError("Replay evidence failed its content hash.")
                    blob = json.loads(evidence_bytes)
                    if blob.get("ok") and (
                        blob.get("repo") != key.split("#")[0] or blob.get("as_of") != as_of
                    ):
                        raise ValueError("Wrong repository or date in historical evidence.")
                    refs.update(evidence_from(blob))
                    counts["checked_tool_blobs"] += 1
                if method != "B0":
                    _, _, removed = check_finish(answer, refs, as_of)
                    normalized, _ = bounded_evidence(raw["answer"])
                    original = {"as_of": as_of, **normalized}
                    _, _, original_removed = check_finish(original, refs, as_of)
                    if (
                        not FINISH_VALIDATOR.is_valid(original)
                        or removed
                        or original_removed
                        or any(ref not in refs for ref in raw["answer"]["evidence_refs"])
                    ):
                        raise ValueError("An output cites evidence outside its own historical trace.")
                counts["outputs_with_optional_refs_trimmed"] += bool(r.get("optional_refs_trimmed"))
                counts["optional_refs_trimmed"] += r.get("optional_refs_trimmed", 0)
                statuses[r.get("case_status", "completed")] += 1
                counts["predictions"] += 1
                counts["confirmed_model_calls"] += r.get("rounds", len(trace))
                counts["reused_pilot_predictions"] += bool(r.get("reused_pilot"))
                counts["above_wall_clock"] += bool(r.get("after_deadline"))
                counts["uncaptured_wall_time"] += r["elapsed_seconds"] is None
    return {
        "passed": True,
        "predictions_sha256": prediction_set.hexdigest(),
        "methods": {k: len(v) for k, v in assignments.items()},
        "counts": dict(counts),
        "statuses": dict(statuses),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("study-dir", "m1-dir", "retest-dir", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    parts = allowed_partitions(a.m1_dir)
    rows = {f"{r['repo']}#{r['number']}": r for r in load(a.m1_dir / "records/dev.json")}
    assignments = {**{m: parts["dev"] for m in MAIN}, **{m: parts["dev_ablation"] for m in ABLATIONS}}
    result = verify_runs(
        a.study_dir, assignments, rows, a.m1_dir, load(ROOT / "configs/experiment.json"), a.retest_dir
    )
    result["source_contract"] = load(a.study_dir / "run-contract.json")["hash"]
    write_json(a.output, result)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
