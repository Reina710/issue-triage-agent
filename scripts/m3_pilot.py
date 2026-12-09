"""Run or independently report the sealed thirty-issue dev pilot."""

import argparse
import json
import os
import sqlite3
import subprocess
from hashlib import file_digest, sha256
from pathlib import Path
from statistics import median

from m1_probe import load
from m2_embeddings import REVISION, Encoder
from m2_tools import Repository, Tools, canonical
from m3_agent import Replay, Runner
from m3_bailian import Bailian
from model_identity import verify_model_window

ROOT = Path(__file__).resolve().parents[1]


def checksum(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def freeze(path, contract):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        current = load(path)
        if current["contract"] != contract:
            raise ValueError("The stored pilot contract changed. Reconcile before starting another paid run.")
        return current
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    value = {"commit": commit, "contract": contract, "run_id": sha256(canonical(contract)).hexdigest()}
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
    return value


def report(folder, m1_dir, ids, lock):
    rows = []
    with sqlite3.connect((m1_dir / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True) as db:
        for key in ids:
            run = lock["run_id"] + "/" + key
            result = load(folder / "results" / (key.replace("/", "_") + ".json"))
            calls = db.execute(
                "SELECT state,usage_json,cny_ceiling FROM agent_calls WHERE run=? ORDER BY turn", (run,)
            ).fetchall()
            if not calls or any(row[0] != "done" for row in calls) or len(calls) != len(result["trace"]):
                raise ValueError("Pilot result and metered calls disagree.")
            usages = [json.loads(row[1]) for row in calls]
            cost = round(sum(row[2] for row in calls), 9)
            if abs(cost - result["cny_ceiling"]) > 1e-9:
                raise ValueError("Pilot cost differs from saved run.")
            rows.append(
                {
                    "issue": key,
                    "rounds": len(calls),
                    "cost_cny": cost,
                    "prompt_tokens": sum(u["prompt_tokens"] for u in usages),
                    "completion_tokens": sum(u["completion_tokens"] for u in usages),
                    "cached_input_tokens": sum(
                        (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) for u in usages
                    ),
                    "seconds": result["elapsed_seconds"],
                    "budget_exhausted": result["budget_exhausted"],
                    "ungrounded": result["ungrounded"],
                    "self_check_retries": result["self_check_retries"],
                }
            )
    n = len(rows)
    costs = [row["cost_cny"] for row in rows]
    return {
        "snapshot": lock["contract"]["model"]["api_model"],
        "code_commit": lock["commit"],
        "pilot_sha256": lock["contract"]["pilot"],
        "run_id": lock["run_id"],
        "n": n,
        "calls": sum(r["rounds"] for r in rows),
        "total_cny_ceiling": round(sum(costs), 9),
        "mean_cny_ceiling": round(sum(costs) / n, 9),
        "median_cny_ceiling": round(median(costs), 9),
        "max_cny_ceiling": max(costs),
        "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
        "completion_tokens": sum(r["completion_tokens"] for r in rows),
        "cached_input_tokens": sum(r["cached_input_tokens"] for r in rows),
        "mean_seconds": round(sum(r["seconds"] for r in rows) / n, 3),
        "budget_exhausted": sum(r["budget_exhausted"] for r in rows),
        "runs_with_ungrounded": sum(r["ungrounded"] > 0 for r in rows),
        "issues": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("m1-dir", "m2-dir", "pilot-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--output", type=Path)
    a = parser.parse_args()
    folder = a.pilot_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        parser.error("Keep raw pilot runs outside the published tree.")
    config = load(ROOT / "configs/experiment.json")
    verify_model_window(config)
    path = a.m1_dir / "manifests/dev_pilot.json"
    pilot_hash = checksum(path)
    ids = load(path)
    main_repos = config["repositories"]["main"]
    if (
        pilot_hash != load(ROOT / "docs/m1-sha256.json")["dev_pilot"]
        or len(ids) != len(set(ids))
        or len(ids) != config["budget"]["post_m3_pilot_issues"]
        or any(key.split("#")[0] not in main_repos for key in ids)
    ):
        raise ValueError("Unexpected pilot partition.")
    if a.report_only:
        lock = load(folder / "pilot-lock.json")
        if lock["contract"]["pilot"] != pilot_hash or lock["contract"]["model"] != config["model"]:
            raise ValueError("Stored report belongs to another pilot or model.")
    else:
        secret = os.environ.get("DASHSCOPE_API_KEY")
        if not secret:
            parser.error("Set the Beijing DASHSCOPE_API_KEY for the pilot.")
        files = [a.m1_dir / "inputs/dev.json"]
        for repo in main_repos:
            slug = repo.replace("/", "_")
            files.extend([a.m2_dir / "histories" / f"{slug}.jsonl", a.m2_dir / "activity" / f"{slug}.json"])
        sources = [
            *sorted((ROOT / "scripts").glob("m2_*.py")),
            *sorted((ROOT / "scripts").glob("m3_*.py")),
            ROOT / "scripts/model_identity.py",
            ROOT / "scripts/m1_gold.py",
            ROOT / "scripts/m1_probe.py",
            ROOT / "scripts/delivery.py",
        ]
        contract = {
            "model": config["model"],
            "pilot": pilot_hash,
            "runner": config["runner"],
            "encoder": REVISION,
            "sources": {p.name: checksum(p) for p in sources},
            "inputs": [checksum(p) for p in files],
        }
        lock = freeze(folder / "pilot-lock.json", contract)
        encoder = Encoder(a.m2_dir / "bge")
        client = Bailian(config, a.m1_dir, secret)
        try:
            inputs = load(files[0])
            runner = Runner(config["model"], client, config["runner"], folder / "replay")
            for repo in main_repos:
                repository = Repository.load(a.m2_dir, repo, encoder)
                for key in ids:
                    owner, number = key.split("#")
                    if owner != repo:
                        continue
                    out = folder / "results" / (key.replace("/", "_") + ".json")
                    if out.exists():
                        continue
                    tools = Tools(repository, repository.issues.rows[int(number)]["created"])
                    result = runner.run(lock["run_id"] + "/" + key, tools, inputs[key])
                    Replay.write(out, canonical(result))
                    print(f"{key} steps={len(result['trace'])} cny={result['cny_ceiling']:.7f}", flush=True)
        finally:
            client.close()
            encoder.close()
    data = report(folder, a.m1_dir, ids, lock)
    if a.output:
        a.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in data.items() if k != "issues"}, indent=2))


if __name__ == "__main__":
    main()
