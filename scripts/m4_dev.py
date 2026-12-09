"""Run a fixed baseline on a verified dev partition. B2 runs entirely offline."""

import argparse
import os
from hashlib import sha256
from pathlib import Path

from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository, Tools, canonical
from m3_agent import Replay
from m3_bailian import Bailian
from m3_pilot import checksum
from m4_baselines import run_baseline
from model_identity import verify_model_window

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", choices=["B0", "B1", "B2"])
    parser.add_argument("--partition", choices=["dev", "dev_ablation", "dev_pilot"], default="dev")
    parser.add_argument("--m1-dir", type=Path, required=True)
    parser.add_argument("--m2-dir", type=Path, required=True)
    parser.add_argument("--runs-dir", type=Path, required=True)
    a = parser.parse_args()
    if a.runs_dir.resolve().is_relative_to(ROOT) and not a.runs_dir.resolve().is_relative_to(ROOT / ".local"):
        parser.error("Keep per-issue text and model outputs in the private run directory.")
    config = load(ROOT / "configs/experiment.json")
    mappings = load(ROOT / "configs/label_map/selected.json")["repositories"]
    verify_model_window(config)
    manifest = a.m1_dir / "manifests" / f"{a.partition}.json"
    if checksum(manifest) != load(ROOT / "docs/m1-sha256.json")[a.partition]:
        raise ValueError("The dev partition does not match the frozen manifest.")
    ids = load(manifest)
    inputs = load(a.m1_dir / "inputs/dev.json")
    source_files = [
        *sorted((ROOT / "scripts").glob("m2_*.py")),
        *sorted((ROOT / "scripts").glob("m3_*.py")),
        *sorted((ROOT / "scripts").glob("m4_*.py")),
        ROOT / "configs/experiment.json",
        ROOT / "configs/label_map/selected.json",
    ]
    source_key = sha256(canonical([checksum(p) for p in source_files])).hexdigest()
    encoder = Encoder(a.m2_dir / "bge")
    client = None
    if a.baseline != "B2":
        secret = os.environ.get("DASHSCOPE_API_KEY")
        if not secret:
            parser.error("A Beijing API key is required by the selected model baseline.")
        client = Bailian(config, a.m1_dir, secret)
    try:
        for repo in config["repositories"]["main"]:
            repository = Repository.load(a.m2_dir, repo, encoder)
            slug = repo.replace("/", "_")
            data_key = sha256(
                canonical(
                    [
                        checksum(a.m2_dir / "histories" / f"{slug}.jsonl"),
                        checksum(a.m2_dir / "activity" / f"{slug}.json"),
                    ]
                )
            ).hexdigest()
            for key in ids:
                owner, number = key.split("#")
                if owner != repo:
                    continue
                run = f"{a.baseline}/{source_key}/{data_key}/{key}/{sha256(canonical(inputs[key])).hexdigest()}"
                out = a.runs_dir / a.baseline / (key.replace("/", "_") + ".json")
                if out.exists():
                    if load(out)["run_id"] != run:
                        raise ValueError("A prior dev result uses another source or corpus version.")
                    continue
                toolbox = Tools(repository, repository.issues.rows[int(number)]["created"])
                result = run_baseline(
                    a.baseline,
                    run,
                    inputs[key],
                    toolbox,
                    config["model"],
                    client,
                    config["runner"],
                    a.runs_dir / "replay",
                    mappings[repo],
                )
                Replay.write(out, canonical({"run_id": run, **result}))
        print(f"{a.baseline}: {len(ids)} dev results verified.")
    finally:
        encoder.close()
        if client:
            client.close()


if __name__ == "__main__":
    main()
