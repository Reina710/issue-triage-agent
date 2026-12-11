"""Measure the current full Agent and its as-of retrieval once per M8 comparison issue."""

import argparse
import os
import sys
from getpass import getpass
from pathlib import Path
from threading import Event

from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_snapshot import Snapshots
from m2_tools import Repository, Tools
from m3_pilot import checksum
from m8_data import read_rows
from m8_route import retrieval
from model_identity import verify_model_window
from study_engine import ROOT, StudyClient, run_jobs, source_hashes, study_lock
from study_io import stable_io
from study_transport import StudyBailian


def case_path(folder, name, key):
    return folder / name / (key.replace("/", "_") + ".json")


def load_repo(a, repo, encoder, history, activity):
    import json

    slug = repo.replace("/", "_")
    with history.open(encoding="utf8") as stream:
        issues = IssueIndex([json.loads(line) for line in stream], encoder)
    snapshots = Snapshots(
        a.m2_dir / f"{slug}.git", load(activity)["events"], a.study_dir / "trees" / slug, encoder
    )
    return Repository(issues, snapshots, repo)


def run(a):
    cfg = load(ROOT / "configs/experiment.json")
    verify_model_window(cfg)
    phase = a.phase
    source = a.m2_dir if phase == "calibration" else a.m6_dir / "data"
    if phase == "time":
        from m8_protocol import check_open

        check_open(a.m1_dir, a.study_dir)
    data = load(a.study_dir / ("data-manifest.json" if phase == "calibration" else "time-manifest.json"))
    path = a.study_dir / f"{phase}-inputs.jsonl"
    if checksum(path) != data[f"{phase}_inputs_sha256"]:
        raise ValueError("Classifier inputs changed.")
    inputs = {r["id"]: r for r in read_rows(path)}
    files = {}
    m5_inputs = load(a.m5_dir / "run-contract.json")["contract"]["inputs"]
    enrolled = cfg["repositories"]["main"]
    for i, repo in enumerate(enrolled):
        slug = repo.replace("/", "_")
        history = source / "histories" / f"{slug}.jsonl"
        activity = source / "activity" / f"{slug}.json"
        digests = [checksum(history), checksum(activity)]
        if phase == "calibration":
            expected = m5_inputs[1 + 2 * i : 3 + 2 * i]
        else:
            hist = load(ROOT / "docs/m6-integrity.json")["historical_inputs"][repo]
            expected = [hist["history_sha256"], hist["activity_sha256"]]
        if digests != expected:
            raise ValueError("Historical inputs changed.")
        files[repo] = digests
    folder = a.study_dir / "reference" / phase
    tag = study_lock(
        folder,
        {
            "phase": phase,
            "inputs": checksum(path),
            "historical": files,
            "model": cfg["model"],
            "runner": cfg["runner"],
            "full_agent_sources": source_hashes(),
            "orchestrator": checksum(Path(__file__)),
            "retrieval_source": checksum(ROOT / "scripts/m8_route.py"),
        },
    )
    key = os.environ.get("DASHSCOPE_API_KEY")
    if not key:
        if not sys.stdin.isatty():
            raise ValueError("Use an interactive terminal or set DASHSCOPE_API_KEY.")
        key = getpass("Run credential: ")
    provider = StudyBailian(cfg, a.m1_dir, key)
    stop = Event()
    encoder = Encoder(a.m2_dir / "bge")
    try:
        with stable_io():
            for repo in enrolled:
                slug = repo.replace("/", "_")
                repository = load_repo(
                    a,
                    repo,
                    encoder,
                    source / "histories" / f"{slug}.jsonl",
                    source / "activity" / f"{slug}.json",
                )
                jobs = []
                for k, initial in inputs.items():
                    owner, number = k.split("#")
                    if owner != repo:
                        continue
                    history = repository.issues.rows[int(number)]
                    when = history["created"]
                    out = case_path(folder, "search", k)
                    if not out.exists():
                        write_json(out, retrieval(Tools(repository, when), initial))
                    jobs.append(
                        (
                            folder,
                            "m8/" + tag,
                            "Agent",
                            k,
                            initial,
                            repository,
                            when,
                            cfg,
                            StudyClient(provider, stop),
                            {},
                        )
                    )
                run_jobs(jobs, a.workers, stop)
                print(repo, "full Agent decisions", len(jobs), flush=True)
    finally:
        encoder.close()
        provider.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["calibration", "time"])
    for name in ("m1", "m2", "m5", "m6", "study"):
        p.add_argument("--" + name + "-dir", type=Path, required=True)
    p.add_argument("--workers", type=int, default=6, choices=range(1, 13))
    a = p.parse_args()
    if a.study_dir.resolve().is_relative_to(ROOT) and not a.study_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        p.error("Keep research data private.")
    run(a)


if __name__ == "__main__":
    main()
