"""Collect an additional prespecified, disjoint development panel for duplicate adjudication."""

import argparse
import os
from getpass import getpass
from hashlib import sha256
from pathlib import Path
from threading import Event

from candidate_dev_runs import panel
from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository, canonical
from m3_pilot import checksum
from m8_data import input_text, split_dev
from model_identity import verify_model_window
from study_engine import ROOT, StudyClient, run_jobs, study_lock
from study_io import stable_io
from study_transport import StudyBailian


def confirmation(m1, m2, m8):
    cfg, primary, contract = panel(m1, m2, m8)
    inputs_path = m1 / "inputs/dev.json"
    locks = load(ROOT / "docs/m8-preregistration.json")["locks"]["development"]
    if checksum(inputs_path) != locks["initial_inputs_sha256"]:
        raise ValueError("Development inputs changed.")
    inputs = {k: input_text(v) for k, v in load(inputs_path).items()}
    records = {f"{r['repo']}#{r['number']}": r for r in load(m1 / "records/dev.json")}
    fit, reserved, _ = split_dev(load(m1 / "manifests/dev.json"), records, inputs, load(ROOT / "configs/cascade.json"))
    if reserved != {row["id"] for row in primary} or fit & reserved:
        raise ValueError("Confirmation panel overlaps the primary comparison.")
    positives = [k for k in fit if records[k]["duplicate_gold"]]
    negatives = [k for k in fit if not records[k]["duplicate_gold"] and not records[k]["duplicate_ambiguous"]
                 and records[k]["label_gold"] != "duplicate"]
    negatives.sort(key=lambda k: sha256(("duplicate-comparison-v1/" + k).encode()).digest())
    keys = sorted(positives + negatives[:95])
    gold = {k: {"duplicate_gold": records[k]["duplicate_gold"], "negative": not records[k]["duplicate_gold"],
                "as_of": records[k]["created_at"]} for k in keys}
    rows = [{"id": k, **inputs[k]} for k in keys]
    return cfg, rows, gold, {**contract, "inputs": sha256(canonical(rows)).hexdigest(),
                             "cohort": sha256(canonical(keys)).hexdigest(),
                             "selection_sha256": checksum(Path(__file__))}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("m1", "m2", "m8", "output"):
        p.add_argument("--" + n + "-dir", type=Path, required=True)
    p.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    a = p.parse_args()
    cfg, rows, _, contract = confirmation(a.m1_dir, a.m2_dir, a.m8_dir)
    verify_model_window(cfg)
    folder = a.output_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        p.error("Use a private directory for issue traces.")
    tag = study_lock(folder, contract)
    key = os.environ.get("DASHSCOPE_API_KEY") or getpass("Run credential: ")
    client = StudyBailian(cfg, a.m1_dir, key)
    stop = Event()
    encoder = Encoder(a.m2_dir / "bge")
    try:
        with stable_io():
            for repo in cfg["repositories"]["main"]:
                repository = Repository.load(a.m2_dir, repo, encoder)
                jobs = []
                for row in rows:
                    owner, number = row["id"].split("#")
                    if owner == repo:
                        when = repository.issues.rows[int(number)]["created"]
                        initial = {"title": row["title"], "body": row["body"]}
                        jobs.append((folder, "symptom-prefix/" + tag, "Agent", row["id"], initial, repository,
                                     when, cfg, StudyClient(client, stop), {}))
                run_jobs(jobs, a.workers, stop)
                print(repo, "completed", len(jobs), flush=True)
    finally:
        encoder.close()
        client.close()


if __name__ == "__main__":
    main()
