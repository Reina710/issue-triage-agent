"""Attach one source file named by the reporter after verifying its historical contents."""

import subprocess
from hashlib import sha256
from time import monotonic

from explicit_source import mentions, resolve_paths
from m2_tools import canonical
from m3_agent import FIELDS, check_finish, evidence_from
from triage_candidates import eligible, verified_actions, verified_object


def append_named(
    original, deployed, box, initial, replay, original_store, prior_store, wall_end
):
    answer = deployed["answer"]
    files = answer["files"]
    deadline = min(wall_end - 0.5, monotonic() + 4)
    if (
        not eligible(original)
        or len(files) >= FIELDS["files"]["maxItems"]
        or monotonic() >= deadline
    ):
        return deployed
    repo, when = box.repository.repo, box.as_of
    names = mentions(initial, repo)
    if not names or len(answer["evidence_refs"]) >= FIELDS["evidence_refs"]["maxItems"]:
        return deployed
    try:
        snapshot = box.repository.snapshots
        rev = snapshot.revision(when)
        entries = snapshot.entries(rev["commit"], deadline)
        paths = resolve_paths(names, (p for p, _, _ in entries))
        seen = {f["path"] for f in files}
        target = next((p for p in paths if p not in seen), None)
        if not target or monotonic() >= deadline:
            return deployed
        args = {"as_of": when, "path": target, "start": 1, "end": 3}
        started = monotonic()
        obj, h = replay.tool("read_file", args, box, deadline)
        op = {
            "name": "read_file",
            "args_sha256": sha256(canonical(args)).hexdigest(),
            "result_sha256": h,
            "refs": list(evidence_from(obj)),
            "error": obj.get("error", {}).get("code"),
            "seconds": round(monotonic() - started, 4),
        }
        history = deployed.get("candidate_searches", [])
        observed = {**deployed, "candidate_searches": [*history, op]}
        if not obj.get("ok") or monotonic() >= deadline:
            return observed
        data = verified_object(replay.folder, h, repo, when)["data"]
        if data["path"] != target or data["commit"] != rev["commit"]:
            raise ValueError(
                "The named source receipt points to a different file or snapshot."
            )
        ref = data["ref"]
        refs = {
            k: v
            for _, d in verified_actions(original, original_store, repo, when)
            for k, v in evidence_from({"ok": True, "data": d}).items()
        }
        for a in history:
            refs.update(
                evidence_from(
                    verified_object(prior_store, a["result_sha256"], repo, when)
                )
            )
        refs.update(evidence_from(obj))
        candidate = {
            **answer,
            "files": [*files, {"path": target, "evidence": ref}],
            "evidence_refs": list(dict.fromkeys([*answer["evidence_refs"], ref])),
        }
        valid, errors, trimmed = check_finish(
            {"as_of": when, **candidate}, refs, when, repo
        )
        if errors or trimmed or valid != candidate:
            raise ValueError("Named source failed finish validation.")
        if monotonic() >= deadline:
            return observed
        return {**observed, "answer": valid, "named_source_path": target}
    except (LookupError, OSError, TimeoutError, subprocess.TimeoutExpired):
        return deployed
