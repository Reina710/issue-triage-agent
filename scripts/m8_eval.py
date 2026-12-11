"""Register the calibrated M8 threshold, open the fixed time archive, score and verify the paired study."""

import argparse
import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m6_report import costs
from m8_data import SETTINGS, read_rows
from m8_metrics import choose_threshold, comparison, observations
from m8_protocol import (
    DEV_REPORT,
    REGISTRATION,
    REPORT,
    check_open,
    check_registration,
    completed,
    open_time,
    register,
)
from study_engine import ROOT


def predictions(a, phase):
    source = a.study_dir / f"{phase}-inputs.jsonl"
    output = a.study_dir / f"{phase}-predictions.json"
    if output.exists():
        if (
            load(output)["input_sha256"] != checksum(source)
            or load(output)["adapter_sha256"] != load(a.study_dir / "training.json")["adapter_sha256"]
        ):
            raise ValueError("Existing local predictions disagree with frozen inputs or weights.")
        return
    if not a.python or not a.base:
        raise ValueError("Provide the GPU Python executable and pinned base directory.")
    subprocess.run(
        [
            str(a.python.resolve()),
            "-B",
            str(ROOT / "scripts/m8_local.py"),
            "predict",
            "--base",
            str(a.base.resolve()),
            "--study-dir",
            str(a.study_dir.resolve()),
            "--input",
            str(source.resolve()),
            "--output",
            str(output.resolve()),
        ],
        check=True,
    )


def calibration(a):
    data, raw_sha = observations("calibration", a.study_dir, a.m1_dir)
    cfg = load(SETTINGS)
    threshold, grid = choose_threshold(data, cfg)
    report = {
        "threshold": threshold,
        "threshold_grid": grid,
        "comparison": comparison(data, threshold, cfg),
        "reference_decisions_sha256": raw_sha,
        "data": load(a.study_dir / "data-manifest.json"),
    }
    return report


def time_report(a):
    reg = check_registration(a.study_dir)
    msg = check_open(a.m1_dir, a.study_dir)
    cfg = load(SETTINGS)
    data, raw_sha = observations("time", a.study_dir, a.m1_dir)
    threshold = reg["threshold"]
    cmp = comparison(data, threshold, cfg)
    bas = cmp["methods"]["agent"]["label"]["macro_f1"]
    cas = cmp["methods"]["cascade"]
    delta = None if bas is None else cas["label"]["macro_f1"] - bas
    lower, upper = cas["cost"]["saving_interval_unconfirmed"]
    quality_ok = None if delta is None else delta >= -cfg["max_macro_f1_loss"] - 1e-12
    cost_ok = True if lower >= cfg["min_cloud_saving"] else False if upper < cfg["min_cloud_saving"] else None
    passed = (
        False if False in (quality_ok, cost_ok) else True if (quality_ok, cost_ok) == (True, True) else None
    )
    commit = msg["commit"]
    blob = subprocess.check_output(["git", "-C", str(ROOT), "show", f"{commit}:docs/m8-preregistration.json"])
    commit_time = subprocess.check_output(
        ["git", "-C", str(ROOT), "show", "-s", "--format=%cI", commit], text=True
    ).strip()
    if sha256(blob).hexdigest() != checksum(REGISTRATION) or max(
        datetime.fromisoformat(commit_time), datetime.fromisoformat(reg["registered_at_utc"])
    ) > datetime.fromisoformat(msg["opened_utc"]):
        raise ValueError("The registered threshold must precede secondary time access.")
    train = read_rows(a.study_dir / "train.jsonl")
    calibration_rows = read_rows(a.study_dir / "calibration-inputs.jsonl")
    formal = read_rows(a.study_dir / "time-inputs.jsonl")
    sets = [{r["id"] for r in rows} for rows in (train, calibration_rows, formal)]
    if sets[0] & sets[1] or sets[0] & sets[2] or sets[1] & sets[2]:
        raise ValueError("A training, calibration or time issue appears twice.")

    def texts(rows):
        return {sha256(canonical([r["title"], r["body"]])).hexdigest() for r in rows}

    identity = load(a.m1_dir / "bailian-identity.json")
    return {
        "threshold": threshold,
        "time": cmp,
        "reference_decisions_sha256": raw_sha,
        "criteria": {
            "macro_f1_delta": delta,
            "quality_ok": quality_ok,
            "cloud_cost_ok": cost_ok,
            "joint_pass": passed,
            "primary_status": "descriptive" if delta is None else "scored",
        },
        "opening": {k: v for k, v in msg.items() if k != "study_dir"},
        "model_identity": identity,
        "audit": {
            "train_n": len(train),
            "calibration_n": len(calibration_rows),
            "time_n": len(formal),
            "overlapping_ids": 0,
            "train_calibration_identical_texts": len(texts(train) & texts(calibration_rows)),
            "train_time_identical_texts": len(texts(train) & texts(formal)),
            "time_predictions_sha256": checksum(a.study_dir / "time-predictions.json"),
            "adapter_sha256": reg["locks"]["training"]["adapter_sha256"],
        },
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("calibrate", "open", "evaluate", "verify"))
    for k in ("m1", "m6", "study"):
        p.add_argument("--" + k + "-dir", type=Path, required=True)
    p.add_argument("--python", type=Path)
    p.add_argument("--base", type=Path)
    a = p.parse_args()
    if a.study_dir.resolve().is_relative_to(ROOT) and not a.study_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        p.error("Use a private study directory.")
    if a.mode == "calibrate":
        predictions(a, "calibration")
        report = calibration(a)
        if DEV_REPORT.exists() and load(DEV_REPORT) != report and REGISTRATION.exists():
            raise ValueError("The registered threshold cannot be recalibrated.")
        write_json(DEV_REPORT, report)
        register(a.study_dir, report["threshold"], report["reference_decisions_sha256"])
        print("Registered dev threshold", report["threshold"], checksum(REGISTRATION))
        return
    if a.mode == "open":
        print("Time archive", open_time(a.m1_dir, a.m6_dir, a.study_dir)["n"])
        return
    check_open(a.m1_dir, a.study_dir)
    if a.mode == "verify":
        if (
            not completed(a.m1_dir, a.study_dir)
            or calibration(a) != load(DEV_REPORT)
            or time_report(a)
            != {k: v for k, v in load(REPORT).items() if k != "cumulative_budget_at_completion"}
        ):
            raise ValueError("Published M8 results fail offline reproduction.")
        print("Verified all private receipts, decisions, hashes, predictions and development threshold.")
        return
    if completed(a.m1_dir, a.study_dir):
        print("Verified already completed M8 time evaluation.")
        return
    predictions(a, "time")
    report = time_report(a)
    cfg = load(ROOT / "configs/experiment.json")
    with closing(
        sqlite3.connect((a.m1_dir / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        report["cumulative_budget_at_completion"] = costs(db, cfg["model"], cfg["budget"]["IA_BUDGET_CNY"])
    write_json(REPORT, report)
    completed(a.m1_dir, a.study_dir, seal=True)
    print(json.dumps(report["criteria"]))


if __name__ == "__main__":
    main()
