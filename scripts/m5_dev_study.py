"""Measure all four systems on dev and four applicable ablations on the sealed 200."""

import argparse
import os
from collections import Counter
from pathlib import Path
from threading import Event

from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository
from m3_pilot import checksum
from model_identity import verify_model_window
from pilot_compat import verify_sources
from study_transport import StudyBailian
from study_engine import (
    ABLATIONS,
    MAIN,
    ROOT,
    StudyClient,
    run_jobs,
    source_hashes,
    study_lock,
)


def allowed_partitions(m1):
    hashes = load(ROOT / "docs/m1-sha256.json")
    output = {}
    for name in ("dev", "dev_ablation", "dev_pilot"):
        path = m1 / "manifests" / f"{name}.json"
        if checksum(path) != hashes[name]:
            raise ValueError("Changed frozen dev manifest.")
        output[name] = load(path)
    if len(output["dev_ablation"]) != 200 or set(output["dev_ablation"]) & set(output["dev_pilot"]):
        raise ValueError("Invalid ablation partition.")
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for path in ("m1-dir", "m2-dir", "retest-dir", "study-dir"):
        p.add_argument("--" + path, type=Path, required=True)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    if a.study_dir.resolve().is_relative_to(ROOT) and not a.study_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        p.error("Private study outputs must be outside the published tree.")
    config = load(ROOT / "configs/experiment.json")
    verify_model_window(config)
    parts = allowed_partitions(a.m1_dir)
    dev, ablation, pilot = parts["dev"], set(parts["dev_ablation"]), set(parts["dev_pilot"])
    retest = load(a.retest_dir / "pilot-lock.json")
    gate = load(a.retest_dir / "acceptance.json")
    if gate.get("run_id") != retest["run_id"] or gate.get("passed") is not True:
        raise ValueError("The thirty-case corrected pilot must pass its recorded checks.")
    hashes = source_hashes()
    if retest["contract"]["runner"] != config["runner"] or retest["contract"]["model"] != config["model"]:
        raise ValueError("The measured runner differs from the accepted pilot.")
    accounting_changes = verify_sources(ROOT, retest, hashes)
    files = [a.m1_dir / "inputs/dev.json"]
    for repo in config["repositories"]["main"]:
        slug = repo.replace("/", "_")
        files.extend([a.m2_dir / "histories" / f"{slug}.jsonl", a.m2_dir / "activity" / f"{slug}.json"])
    digests = [checksum(path) for path in files]
    if digests != retest["contract"]["inputs"]:
        raise ValueError("The measured development corpus differs from the corrected pilot.")
    contract = {
        "model": config["model"],
        "runner": config["runner"],
        "sources": hashes,
        "inputs": digests,
        "orchestrator_sha256": checksum(Path(__file__)),
        "ablation_sha256": checksum(a.m1_dir / "manifests/dev_ablation.json"),
        "dev_sha256": checksum(a.m1_dir / "manifests/dev.json"),
        "pilot": retest["run_id"],
        "reviewed_accounting_changes": accounting_changes,
        "unacknowledged_transport": "Keep full fee ceiling, score the conservative operational fallback, report separately.",
    }
    namespace = study_lock(a.study_dir, contract)
    key = os.environ.get("DASHSCOPE_API_KEY")
    if not key:
        p.error("Set the Beijing model API key.")
    encoder = Encoder(a.m2_dir / "bge")
    provider = StudyBailian(config, a.m1_dir, key)
    stop = Event()
    client = StudyClient(provider, stop)
    mappings = load(ROOT / "configs/label_map/selected.json")["repositories"]
    inputs = load(files[0])
    try:
        for repo in config["repositories"]["main"]:
            repository = Repository.load(a.m2_dir, repo, encoder)
            jobs = []
            for issue in dev:
                owner, number = issue.split("#")
                if owner != repo:
                    continue
                as_of = repository.issues.rows[int(number)]["created"]
                for variant in (*MAIN, *(ABLATIONS if issue in ablation else ())):
                    prior = None
                    if variant == "Agent" and issue in pilot:
                        prior = (
                            a.retest_dir / "results" / (issue.replace("/", "_") + ".json"),
                            retest["run_id"] + "/" + issue,
                        )
                    jobs.append(
                        (
                            a.study_dir,
                            namespace,
                            variant,
                            issue,
                            inputs[issue],
                            repository,
                            as_of,
                            config,
                            client,
                            mappings[repo],
                            prior,
                        )
                    )
            print(repo, dict(Counter(j[2] for j in jobs)), flush=True)
            run_jobs(jobs, a.workers, stop)
    finally:
        provider.close()
        encoder.close()


if __name__ == "__main__":
    main()
