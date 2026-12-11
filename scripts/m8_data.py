"""Build the distillation and calibration tables exclusively from the frozen development archive."""

import argparse
import json
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m2_search import redact
from m2_tools import canonical
from m3_agent import FINISH_VALIDATOR, LABELS, conservative, evidence_from
from m3_pilot import checksum
from study_engine import ABLATIONS, MAIN, ROOT
from study_report import at_deadline

SETTINGS = ROOT / "configs/cascade.json"


def input_text(initial):
    return {"title": redact(initial["title"][:500]), "body": redact(initial["body"][:3600])}


def split_dev(keys, records, inputs, settings):
    groups = defaultdict(list)
    parent = {k: k for k in keys}
    texts = {}

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for k in keys:
        row = records[k]
        groups[row["repo"], row["label_gold"]].append(k)
        digest = sha256(canonical(inputs[k])).hexdigest()
        target = f"{row['repo']}#{row['duplicate_gold']}"
        for related in (texts.setdefault(digest, k), target):
            if related in parent:
                parent[root(k)] = root(related)
    calibration = set()
    for batch in groups.values():
        ranked = sorted(batch, key=lambda k: sha256(f"{settings['seed']}/{k}".encode()).digest())
        calibration.update(ranked[: round(len(ranked) * settings["calibration_fraction"])])
    reserved = {root(k) for k in calibration}
    fit = {k for k in keys if root(k) not in reserved}
    return fit, calibration, set(keys) - fit - calibration


def verified_teacher(key, row, result, replay):
    delivered = at_deadline(result, 120)
    answer = delivered["answer"]
    trace = delivered["trace"]
    if (
        delivered.get("case_status")
        or not trace
        or trace[-1]["decision"] != "finalized"
        or not trace[-1]["tools"]
        or trace[-1]["tools"][0].get("issues")
        or answer == conservative()
        or not answer["evidence_refs"]
        or result["ungrounded"]
    ):
        return None
    if not FINISH_VALIDATOR.is_valid({"as_of": row["created_at"], **answer}):
        raise ValueError(f"Invalid teacher schema for {key}")
    refs = {}
    for event in trace:
        for action in event["tools"]:
            digest = action.get("result_sha256")
            if not digest:
                continue
            path = replay / "objects" / digest
            if checksum(path) != digest:
                raise ValueError("Teacher evidence hash mismatch.")
            blob = load(path)
            if blob.get("ok") and (blob["repo"] != row["repo"] or blob["as_of"] != row["created_at"]):
                raise ValueError("Teacher evidence exceeds the case scope.")
            refs.update(evidence_from(blob))
    if set(answer["evidence_refs"]) - refs.keys():
        raise ValueError("Teacher citation was not observed.")
    for field, owner, pos in (("duplicates", "issue", 0), ("files", "path", 1)):
        if any(refs.get(x["evidence"], (None, None))[pos] != x[owner] for x in answer[field]):
            raise ValueError("Teacher candidate and observed evidence disagree.")
    return answer["label"]


def save_rows(path, rows):
    from m3_agent import Replay

    Replay.write(path, b"".join(canonical(r) + b"\n" for r in rows))
    return checksum(path)


def read_rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def prepare(m1, m5, retest, folder):
    cfg = load(SETTINGS)
    dev_file = m1 / "manifests/dev.json"
    if checksum(dev_file) != load(ROOT / "docs/m1-sha256.json")["dev"]:
        raise ValueError("Development membership changed.")
    m5_lock = load(m5 / "run-contract.json")
    if (
        m5_lock["hash"] != load(ROOT / "docs/m5-verification.json")["source_contract"]
        or sha256(canonical(m5_lock["contract"])).hexdigest() != m5_lock["hash"]
        or checksum(m1 / "inputs/dev.json") != m5_lock["contract"]["inputs"][0]
    ):
        raise ValueError("Development inputs or M5 teacher contract changed.")
    keys = load(dev_file)
    evidence_digest = sha256()
    ablation = load(m1 / "manifests/dev_ablation.json")
    for method in (*MAIN, *ABLATIONS):
        for k in keys if method in MAIN else ablation:
            name = method + "/" + k.replace("/", "_") + ".json"
            evidence_digest.update(name.encode() + b"\0" + bytes.fromhex(checksum(m5 / name)))
    if evidence_digest.hexdigest() != load(ROOT / "docs/m5-verification.json")["predictions_sha256"]:
        raise ValueError("Archived M5 predictions differ from the published development digest.")
    records = {f"{r['repo']}#{r['number']}": r for r in load(m1 / "records/dev.json")}
    inputs = {k: input_text(v) for k, v in load(m1 / "inputs/dev.json").items()}
    if set(keys) != inputs.keys() or cfg["labels"] != LABELS:
        raise ValueError("Unexpected development inputs or label map.")
    fit, calib, purged = split_dev(keys, records, inputs, cfg)
    train, validation, classification_inputs = [], [], []
    sources, teachers = Counter(), {}
    for k in sorted(keys):
        row = records[k]
        gold = row["label_gold"]
        if gold and (gold not in LABELS or not row["label_evidence"]):
            raise ValueError("Missing historical gold evidence.")
        if k in calib:
            classification_inputs.append({"id": k, **inputs[k]})
            validation.append(
                {
                    "id": k,
                    "gold": gold,
                    "as_of": row["created_at"],
                    "duplicate_gold": row["duplicate_gold"],
                    "files_gold": row["files_gold"],
                    "negative": not row["duplicate_gold"]
                    and not row["duplicate_ambiguous"]
                    and gold != "duplicate",
                }
            )
            continue
        if k not in fit:
            continue
        path = m5 / "Agent" / (k.replace("/", "_") + ".json")
        result = load(path)
        if not result["study_run"].endswith("/Agent/" + k):
            raise ValueError("Teacher identity mismatch.")
        replay = (retest if result.get("reused_pilot") else m5) / "replay"
        teacher = verified_teacher(k, row, result, replay)
        if not (teacher or gold):
            continue
        source = "both" if teacher and gold else "gold" if gold else "teacher"
        sources[source] += 1
        if teacher:
            teachers[k] = checksum(path)
        train.append({"id": k, **inputs[k], "gold": gold, "teacher": teacher})
    if not train or not validation:
        raise ValueError("Empty training or calibration cohort.")
    manifest = {
        "parent_dev_sha256": checksum(dev_file),
        "initial_inputs_sha256": checksum(m1 / "inputs/dev.json"),
        "teacher_results_sha256": sha256(canonical(teachers)).hexdigest(),
        "training_sha256": save_rows(folder / "train.jsonl", train),
        "calibration_inputs_sha256": save_rows(folder / "calibration-inputs.jsonl", classification_inputs),
        "calibration_keys_sha256": save_rows(folder / "calibration-gold.jsonl", validation),
        "total_dev": len(keys),
        "train_n": len(train),
        "calibration_n": len(calib),
        "calibration_labelled": sum(bool(r["gold"]) for r in validation),
        "purged_related": len(purged),
        "no_supervision": len(fit) - len(train),
        "sources": dict(sources),
        "train_gold": dict(Counter(r["gold"] for r in train if r["gold"])),
        "teacher_labels": dict(Counter(r["teacher"] for r in train if r["teacher"])),
        "calibration_gold": dict(Counter(r["gold"] for r in validation if r["gold"])),
    }
    write_json(folder / "data-manifest.json", manifest)
    return manifest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("m1", "m5", "retest", "study"):
        p.add_argument("--" + name + "-dir", type=Path, required=True)
    a = p.parse_args()
    folder = a.study_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        p.error("Keep issue text in a private research directory.")
    print(json.dumps(prepare(a.m1_dir, a.m5_dir, a.retest_dir, folder), indent=2))


if __name__ == "__main__":
    main()
