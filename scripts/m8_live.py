"""Triage one initial issue using the registered local adapter and full Agent on escalation."""

import argparse
import json
import os
import subprocess
import sys
from getpass import getpass
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4

from m1_probe import load
from m2_embeddings import Encoder
from m2_tools import Repository, Tools, canonical
from m3_agent import Runner
from m3_pilot import checksum
from m8_data import SETTINGS, input_text
from m8_protocol import REGISTRATION
from m8_route import retrieval, route
from model_identity import verify_model_window
from study_engine import ROOT, StudyClient
from study_transport import StudyBailian, UnavailableResponse


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", required=True)
    p.add_argument("--as-of", required=True)
    for k in ("input", "python", "base", "study-dir", "m1-dir", "m2-dir"):
        p.add_argument("--" + k, type=Path, required=True)
    a = p.parse_args()
    cfg = load(ROOT / "configs/experiment.json")
    verify_model_window(cfg)
    reg = load(REGISTRATION)
    if (
        a.repo not in cfg["repositories"]["main"]
        or checksum(SETTINGS) != reg["locks"]["cascade_config_sha256"]
        or checksum(ROOT / "configs/experiment.json") != reg["locks"]["config_sha256"]
        or load(a.study_dir / "training.json") != reg["locks"]["training"]
        or checksum(a.study_dir / "adapter/adapter_model.safetensors")
        != reg["locks"]["training"]["adapter_sha256"]
        or checksum(ROOT / "scripts/m8_local.py") != reg["locks"]["runtime_sources"]["m8_local.py"]
    ):
        raise ValueError("Unregistered repository, local inference configuration or adapter.")
    initial = input_text(load(a.input))
    # The GPU worker sees only the local classifier inputs.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"DASHSCOPE_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "HF_TOKEN"}
    }
    proc = subprocess.run(
        [
            str(a.python.resolve()),
            "-B",
            str(ROOT / "scripts/m8_local.py"),
            "one",
            "--base",
            str(a.base.resolve()),
            "--study-dir",
            str(a.study_dir.resolve()),
        ],
        input=canonical({"id": "live", **initial}),
        stdout=subprocess.PIPE,
        env=env,
        check=True,
    )
    prediction = json.loads(proc.stdout)
    encoder = Encoder(a.m2_dir / "bge")
    try:
        toolbox = Tools(Repository.load(a.m2_dir, a.repo, encoder), a.as_of)

        def full():
            secret = os.environ.get("DASHSCOPE_API_KEY")
            if not secret:
                if not sys.stdin.isatty():
                    raise ValueError("Escalation requires the Beijing model credential.")
                secret = getpass("Run credential: ")
            provider = StudyBailian(cfg, a.m1_dir, secret)
            run = "m8-live/" + uuid4().hex
            start = monotonic()
            try:
                runner = Runner(
                    cfg["model"], StudyClient(provider, Event()), cfg["runner"], a.study_dir / "live-replay"
                )
                return runner.run(run, toolbox, initial)
            except UnavailableResponse as cause:
                return provider.abstention(run, start, cause)
            finally:
                provider.close()

        output = route(prediction, reg["threshold"], lambda: retrieval(toolbox, initial), full)
        print(
            json.dumps({"repo": a.repo, "as_of": a.as_of, "local": prediction, **output}, ensure_ascii=True)
        )
    finally:
        encoder.close()


if __name__ == "__main__":
    main()
