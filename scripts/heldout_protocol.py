"""Preregistration checks, audit logging and task-specific sealed memberships."""

from datetime import datetime, timezone
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import subprocess
from uuid import uuid4

from m1_probe import load
from m3_pilot import checksum
from study_engine import ROOT, source_hashes


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def validate_prereg(m1):
    path = ROOT / "docs/preregistration.json"
    if git("show", "HEAD:docs/preregistration.json") != path.read_bytes():
        raise ValueError("The preregistration must be committed unchanged.")
    prereg = load(path)
    cfg = load(ROOT / "configs/experiment.json")
    if (
        prereg["model"] != cfg["model"]
        or prereg["runner"] != cfg["runner"]
        or prereg["budget_cny"] != cfg["budget"]["IA_BUDGET_CNY"]
        or prereg["runner_and_retrieval_hashes"] != source_hashes()
        or prereg["label_map_sha256"] != checksum(ROOT / "configs/label_map/selected.json")
        or prereg["dev_result_sha256"] != checksum(ROOT / "docs/m5-dev-results.json")
        or prereg["dev_verification_sha256"] != checksum(ROOT / "docs/m5-verification.json")
    ):
        raise ValueError("The methods or dev evidence differ from preregistration.")
    git("merge-base", "--is-ancestor", prereg["source_commit"], "HEAD")
    for name, digest in (prereg["runner_and_retrieval_hashes"] | prereg["eval_code_sha256"]).items():
        if sha256(git("show", prereg["source_commit"] + ":scripts/" + name)).hexdigest() != digest:
            raise ValueError("The named source commit does not contain the registered implementation.")
    for name, digest in prereg["eval_code_sha256"].items():
        if checksum(ROOT / "scripts" / name) != digest:
            raise ValueError("The evaluation code changed after preregistration.")
    for name in ("heldout_time", "heldout_repo", "time_probe", "dev"):
        if checksum(m1 / "manifests" / f"{name}.json") != prereg["manifests"][name]:
            raise ValueError("An unopened holdout has a different checksum.")
    for repo, digest in prereg["scoring_record_sha256"].items():
        if checksum(m1 / "records" / (repo.replace("/", "_") + ".json")) != digest:
            raise ValueError("The version of the scoring records changed.")
    return prereg, checksum(path)


def log_event(folder, event):
    path = folder / "heldout_log.jsonl"
    with path.open("a", encoding="utf8", newline="\n") as stream:
        stream.write(
            json.dumps({"utc": datetime.now(timezone.utc).isoformat(), **event}, sort_keys=True) + "\n"
        )
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def session_guard(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "process.lock").open("a+b") as handle:
        if not handle.tell():
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def open_session(folder, prereg_hash, reason=None):
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / "session.json"
    if marker.exists():
        old = load(marker)
        log = folder / "heldout_log.jsonl"
        finished = log.exists() and any(
            json.loads(s)["event"] == "complete" for s in log.read_text(encoding="utf8").splitlines()
        )
        if old["prereg_sha256"] != prereg_hash or (folder / "completed.json").exists() or finished:
            raise ValueError("A sealed session cannot be replaced or rerun after completion.")
        if not reason or not reason.strip():
            raise ValueError("Supply a reason to resume the interrupted holdout session.")
        if not (folder / "heldout_log.jsonl").exists():
            log_event(
                folder,
                {
                    **old,
                    "event": "open",
                    "reason": "Recovered the opening marker before reading heldout memberships.",
                },
            )
        log_event(folder, {**old, "event": "resume", "reason": reason[:200]})
        return old
    session = {"session": uuid4().hex, "prereg_sha256": prereg_hash}
    with marker.open("x", encoding="utf8") as stream:
        json.dump(session, stream)
        stream.flush()
        os.fsync(stream.fileno())
    log_event(
        folder, {**session, "event": "open", "reason": "First measurement under committed preregistration."}
    )
    return session


def bind_dataset(m1, folder, manifests, prereg_hash):
    pair = [manifests[n] for n in ("heldout_time", "heldout_repo")]
    identity = sha256(json.dumps(pair).encode()).hexdigest()
    registry = m1 / "evaluation-sessions"
    registry.mkdir(exist_ok=True)
    marker = registry / (identity + ".json")
    target = {"directory": str(folder.resolve()), "prereg_sha256": prereg_hash}
    try:
        with marker.open("x", encoding="utf8") as stream:
            json.dump(target, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if load(marker) != target:
            raise ValueError("These sealed task memberships are already bound to an evaluation session.")


def task_sets(task):
    return {
        "label": set(task["label"]),
        "files": set(task["files"]),
        "positive": {p["positive"] for p in task["duplicate"]},
        "negative": {p["negative"] for p in task["duplicate"] if p.get("negative")},
    }


def verify_membership(groups, probes, dev):
    if len(probes) != 50 or len(set(probes)) != 50:
        raise ValueError("The separate time probe must contain exactly fifty unique issues.")
    excluded = set(probes) | set(dev)
    for repo, task in groups.items():
        sets = task_sets(task)
        if sets["positive"] & sets["negative"] or len(sets["positive"]) != len(task["duplicate"]):
            raise ValueError("Duplicate positives and matched negatives must be distinct.")
        if len(sets["negative"]) != sum(bool(p.get("negative")) for p in task["duplicate"]) or any(
            len(sets[name]) != len(task[name]) for name in ("label", "files")
        ):
            raise ValueError("Repeated entries in a task-specific holdout.")
        ids = set.union(*sets.values())
        if ids & excluded or any(
            key.rpartition("#")[0] != repo or not key.rpartition("#")[2].isdigit() for key in ids
        ):
            raise ValueError("A heldout issue overlaps development, probes, or another repository.")


def mask_row(key, row, groups):
    result = dict(row)
    result["label_gold"] = row.get("label_gold") if key in groups["label"] else None
    result["files_gold"] = row.get("files_gold") if key in groups["files"] else None
    result["duplicate_gold"] = row.get("duplicate_gold") if key in groups["positive"] else None
    result["duplicate_ambiguous"] = key not in groups["negative"] and key not in groups["positive"]
    return result
