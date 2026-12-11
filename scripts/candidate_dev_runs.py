"""Collect one fresh, metered hardened Agent prefix for each issue in the fixed M8 development panel."""

import argparse
from getpass import getpass
import os
from pathlib import Path
from threading import Event

from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository
from m3_pilot import checksum
from m8_data import read_rows
from model_identity import verify_model_window
from study_engine import ROOT, StudyClient, run_jobs, source_hashes, study_lock
from study_io import stable_io
from study_transport import StudyBailian


def panel(m1, m2, m8):
    cfg = load(ROOT / "configs/experiment.json")
    published = load(ROOT / "docs/m8-preregistration.json")
    inputs = m8 / "calibration-inputs.jsonl"
    gold = m8 / "calibration-gold.jsonl"
    manifest = m1 / "manifests/dev.json"
    locked = published["locks"]["development"]
    if (checksum(inputs) != locked["calibration_inputs_sha256"]
            or checksum(gold) != locked["calibration_keys_sha256"]
            or checksum(manifest) != load(ROOT / "docs/m1-sha256.json")["dev"]):
        raise ValueError("The development panel differs from its published freeze.")
    rows = read_rows(inputs)
    keys = [r["id"] for r in rows]
    if len(keys) != len(set(keys)) or not set(keys) <= set(load(manifest)):
        raise ValueError("Expected a unique development-only panel.")
    historical = {}
    for repo in cfg["repositories"]["main"]:
        slug = repo.replace("/", "_")
        historical[repo] = [checksum(m2 / "histories" / (slug + ".jsonl")), checksum(m2 / "activity" / (slug + ".json"))]
    contract_file = m8 / "reference/calibration/run-contract.json"
    expected = load(contract_file)
    if (checksum(contract_file) != published["locks"]["calibration_reference_contract"]
            or expected["contract"]["historical"] != historical or expected["contract"]["model"] != cfg["model"]):
        raise ValueError("Corpus or model differs from the archived development reference.")
    return cfg, rows, {"inputs": checksum(inputs), "historical": historical, "model": cfg["model"],
                       "runner": cfg["runner"], "full_agent_sources": source_hashes()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("m1", "m2", "m8", "output"):
        p.add_argument("--" + n + "-dir", type=Path, required=True)
    p.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    a = p.parse_args()
    folder = a.output_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        p.error("Keep private traces in a private data directory.")
    cfg, rows, contract = panel(a.m1_dir, a.m2_dir, a.m8_dir)
    verify_model_window(cfg)
    tag = study_lock(folder, {**contract, "collector_sha256": checksum(Path(__file__))})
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
                    owner, n = row["id"].split("#")
                    if owner == repo:
                        jobs.append((folder, "candidate-dev/" + tag, "Agent", row["id"],
                                     {"title": row["title"], "body": row["body"]}, repository,
                                     repository.issues.rows[int(n)]["created"], cfg, StudyClient(client, stop), {}))
                run_jobs(jobs, a.workers, stop)
                print(repo, "completed", len(jobs), flush=True)
    finally:
        encoder.close()
        client.close()


if __name__ == "__main__":
    main()
