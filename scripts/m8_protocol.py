"""Freeze the development-selected cascade and record one secondary use of the original time archive."""

import json
import subprocess
from datetime import UTC, datetime
from hashlib import sha256

from heldout_protocol import mask_row, task_sets
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import SETTINGS, input_text, save_rows
from study_engine import ROOT, source_hashes

REGISTRATION = ROOT / "docs/m8-preregistration.json"
DEV_REPORT = ROOT / "docs/m8-calibration.json"
REPORT = ROOT / "docs/m8-results.json"
REASON = (
    "Secondary paired M8 comparison on the original heldout_time after dev-only training and threshold "
    "registration. The M6 results were already public. No cross-repository holdout is used."
)


def sources():
    names = (
        "m8_data.py",
        "m8_local.py",
        "m8_reference.py",
        "m8_route.py",
        "m8_metrics.py",
        "m8_protocol.py",
        "m8_eval.py",
        "m8_live.py",
        "study_io.py",
        "study_report.py",
        "pilot_billing.py",
        "heldout_protocol.py",
    )
    return {**source_hashes(), **{n: checksum(ROOT / "scripts" / n) for n in names}}


def binding(folder):
    meta = load(folder / "data-manifest.json")
    training = load(folder / "training.json")
    if (
        checksum(folder / "train.jsonl") != meta["training_sha256"]
        or checksum(folder / "calibration-inputs.jsonl") != meta["calibration_inputs_sha256"]
        or checksum(folder / "calibration-gold.jsonl") != meta["calibration_keys_sha256"]
        or training["training_sha256"] != meta["training_sha256"]
        or training["adapter_sha256"] != checksum(folder / "adapter/adapter_model.safetensors")
        or training["adapter_config_sha256"] != checksum(folder / "adapter/adapter_config.json")
        or training["settings_sha256"] != checksum(SETTINGS)
        or training["training_source_sha256"] != checksum(ROOT / "scripts/m8_local.py")
    ):
        raise ValueError(
            "The measured adapter differs from the registered base, training code or development data."
        )
    return {
        "training": training,
        "development": meta,
        "calibration_predictions_sha256": checksum(folder / "calibration-predictions.json"),
        "calibration_reference_contract": checksum(folder / "reference/calibration/run-contract.json"),
        "config_sha256": checksum(ROOT / "configs/experiment.json"),
        "cascade_config_sha256": checksum(SETTINGS),
        "method_sha256": checksum(ROOT / "docs/m8-method.md"),
        "requirements_sha256": checksum(ROOT / "requirements-m8.txt"),
        "runtime_sources": sources(),
    }


def register(folder, threshold, reference_sha):
    cfg = load(SETTINGS)
    record = {
        "threshold": threshold,
        "reference_decisions_sha256": reference_sha,
        "calibration_report_sha256": checksum(DEV_REPORT),
        "locks": binding(folder),
        "threshold_grid": cfg["thresholds"],
        "maximum_absolute_macro_f1_loss": cfg["max_macro_f1_loss"],
        "minimum_mean_cloud_fee_saving": cfg["min_cloud_saving"],
        "min_class_support": cfg["min_class_support"],
        "time_membership_sha256": load(ROOT / "docs/m1-sha256.json")["heldout_time"],
        "prior_m6_opening_log_sha256": checksum(ROOT / "docs/heldout_log.jsonl"),
        "reason": REASON,
    }
    if REGISTRATION.exists():
        old = load(REGISTRATION)
        if {k: v for k, v in old.items() if k != "registered_at_utc"} != record:
            raise ValueError("Existing M8 registration differs.")
        return
    write_json(REGISTRATION, {**record, "registered_at_utc": datetime.now(UTC).isoformat()})


def reference_digest(collection, keys):
    names = {k: k.replace("/", "_") + ".json" for k in keys}
    if len(names) != len(keys) or any(
        {p.name for p in (collection / group).glob("*.json")} != set(names.values())
        for group in ("Agent", "search")
    ):
        raise ValueError("A reference issue or output is missing, duplicated or was added.")
    hashes = {
        k: [checksum(collection / group / name) for group in ("Agent", "search")] for k, name in names.items()
    }
    return sha256(canonical(hashes)).hexdigest()


def check_registration(folder):
    reg = load(REGISTRATION)
    keys = [r["id"] for r in load(DEV_REPORT)["comparison"]["issues"]]
    if (
        reg["locks"] != binding(folder)
        or reg["calibration_report_sha256"] != checksum(DEV_REPORT)
        or reg["prior_m6_opening_log_sha256"] != checksum(ROOT / "docs/heldout_log.jsonl")
        or reg["reference_decisions_sha256"] != reference_digest(folder / "reference/calibration", keys)
    ):
        raise ValueError("A frozen M8 registration dependency changed.")
    return reg


def check_open(m1, folder):
    check_registration(folder)
    msg = load(m1 / "m8-time-opening.json")
    if (
        msg["registration_sha256"] != checksum(REGISTRATION)
        or msg["study_dir"] != str(folder.resolve())
        or msg["reason"] != REASON
    ):
        raise ValueError("The recorded secondary access belongs to another experiment.")
    if (m1 / "m8-time-completed.json").exists():
        completed(m1, folder)
        report = load(REPORT)
        keys = [r["id"] for r in report["time"]["issues"]]
        if reference_digest(folder / "reference/time", keys) != report["reference_decisions_sha256"]:
            raise ValueError("A completed reference output changed.")
    return msg


def open_time(m1, m6, folder):
    reg = check_registration(folder)
    path = m1 / "m8-time-opening.json"
    if path.exists():
        check_open(m1, folder)
    else:
        commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        published = subprocess.check_output(
            ["git", "-C", str(ROOT), "show", f"{commit}:docs/m8-preregistration.json"]
        )
        if sha256(published).hexdigest() != checksum(REGISTRATION):
            raise ValueError("Commit the exact M8 registration before accessing the time archive.")
        with path.open("x", encoding="utf8") as f:
            json.dump(
                {
                    "registration_sha256": checksum(REGISTRATION),
                    "study_dir": str(folder.resolve()),
                    "commit": commit,
                    "opened_utc": datetime.now(UTC).isoformat(),
                    "reason": REASON,
                },
                f,
                sort_keys=True,
            )
    out = folder / "time-manifest.json"
    if out.exists():
        m = load(out)
        if (
            m["registration_sha256"] != checksum(REGISTRATION)
            or m["time_inputs_sha256"] != checksum(folder / "time-inputs.jsonl")
            or m["time_keys_sha256"] != checksum(folder / "time-gold.jsonl")
        ):
            raise ValueError("Materialized time archive changed.")
        return m
    manifest = m1 / "manifests/heldout_time.json"
    if checksum(manifest) != reg["time_membership_sha256"]:
        raise ValueError("Official time membership changed.")
    groups = load(manifest)
    history_lock = load(ROOT / "docs/m6-integrity.json")["historical_inputs"]
    excluded = set(load(m1 / "manifests/dev.json")) | set(load(m1 / "manifests/time_probe.json"))
    initial, gold = [], []
    previous = load(ROOT / "docs/m6-results.json")["included"]
    for repo in load(ROOT / "configs/experiment.json")["repositories"]["main"]:
        allowed = task_sets(groups[repo])
        keys = set().union(*allowed.values())
        if keys & excluded or keys != set(previous[repo]):
            raise ValueError("The earlier time cohort or the development boundary changed.")
        slug = repo.replace("/", "_")
        h = m6 / "data/histories" / f"{slug}.jsonl"
        if checksum(h) != history_lock[repo]["history_sha256"]:
            raise ValueError("Frozen time history changed.")
        records = {r["number"]: r for r in load(m1 / "records" / f"{slug}.json")}
        with h.open(encoding="utf8") as f:
            for line in f:
                v = json.loads(line)
                key = f"{repo}#{v['number']}"
                if key not in keys:
                    continue
                r = mask_row(key, records[v["number"]], allowed)
                if (
                    v["created"] != r["created_at"]
                    or v["body_since"] != v["created"]
                    or v["titles"][0][0] != v["created"]
                ):
                    raise ValueError("Time input is not the creation-time version.")
                initial.append({"id": key, **input_text({"title": v["titles"][0][1], "body": v["body"]})})
                gold.append(
                    {
                        "id": key,
                        "as_of": v["created"],
                        "gold": r["label_gold"],
                        "duplicate_gold": r["duplicate_gold"],
                        "negative": key in allowed["negative"],
                        "files_gold": r["files_gold"],
                    }
                )
        if {r["id"] for r in initial if r["id"].split("#")[0] == repo} != keys:
            raise ValueError("Incomplete time inputs.")
    manifest = {
        "time_inputs_sha256": save_rows(folder / "time-inputs.jsonl", sorted(initial, key=lambda r: r["id"])),
        "time_keys_sha256": save_rows(folder / "time-gold.jsonl", sorted(gold, key=lambda r: r["id"])),
        "registration_sha256": checksum(REGISTRATION),
        "n": len(gold),
    }
    write_json(out, manifest)
    return manifest


def completed(m1, folder, *, seal=False):
    path = m1 / "m8-time-completed.json"
    if not path.exists() and not seal:
        return False
    file = folder / "time-predictions.json"
    if not file.is_file() or not REPORT.is_file():
        raise ValueError("The completed secondary evaluation is incomplete.")
    value = {
        "registration_sha256": checksum(REGISTRATION),
        "report_sha256": checksum(REPORT),
        "predictions_sha256": checksum(file),
        "time_manifest_sha256": checksum(folder / "time-manifest.json"),
    }
    if path.exists():
        if value != load(path):
            raise ValueError("The completed secondary evaluation differs.")
    else:
        with path.open("x", encoding="utf8") as f:
            json.dump(value, f, sort_keys=True)
    return True
