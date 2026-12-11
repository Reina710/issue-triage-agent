"""Deliver authenticated source-line evidence from the historical repair ranking."""

import subprocess
from hashlib import sha256
from time import monotonic

from delivery import bounded_evidence
from m2_tools import canonical
from m3_agent import check_finish, evidence_from
from triage_candidates import eligible, verified_actions, verified_object


def supplement(
    original,
    deployed,
    box,
    initial,
    index,
    replay,
    original_store,
    prior_store,
    deadline,
):
    """Use the original answer and its evidence validator. Retain the deployed list on lookup failure."""
    deadline = min(monotonic() + 6, deadline - 0.25)
    base = original["answer"]["files"]
    prior = deployed["answer"]["files"]
    if len(base) >= 2 or not eligible(original) or monotonic() >= deadline:
        return deployed
    when, repo = box.as_of, box.repository.repo
    searches = []
    try:
        revision, ranked = index.retrieve(when, initial, prior, deadline)
        existing = {r["path"]: r for r in prior}
        files = list(base)
        known = {v["path"] for v in files}
        for path, _, agrees in ranked:
            if len(files) >= 2 or monotonic() >= deadline:
                break
            if path in known:
                continue
            if path in existing:
                item = existing[path]
            else:
                if not agrees:
                    continue
                if len(files) >= len(prior) and deployed["answer"]["label"] not in {
                    "bug",
                    "feature",
                    "docs",
                }:
                    continue
                line = index.anchor(revision, path, initial, deadline)
                args = {"as_of": when, "path": path, "start": line, "end": line + 2}
                start = monotonic()
                obj, digest = replay.tool("read_file", args, box, deadline)
                refs = evidence_from(obj)
                searches.append(
                    {
                        "name": "read_file",
                        "args_sha256": sha256(canonical(args)).hexdigest(),
                        "result_sha256": digest,
                        "refs": list(refs),
                        "error": obj.get("error", {}).get("code"),
                        "seconds": round(monotonic() - start, 4),
                    }
                )
                if not obj.get("ok"):
                    continue
                data = obj["data"]
                if (obj["repo"], obj["as_of"], data["commit"], data["path"]) != (
                    repo,
                    when,
                    revision["commit"],
                    path,
                ):
                    raise ValueError("Cross-snapshot repair evidence.")
                item = {"path": path, "evidence": data["ref"]}
            known.add(path)
            files.append(item)
        for item in prior:
            if len(files) < 2 and item["path"] not in known:
                files.append(item)
                known.add(item["path"])
    except (LookupError, OSError, TimeoutError, subprocess.TimeoutExpired):
        files = prior
    output = {
        **deployed,
        "candidate_searches": [*deployed.get("candidate_searches", []), *searches],
    }
    if files == prior or monotonic() >= deadline:
        return output
    original_actions = verified_actions(original, original_store, repo, when)
    refs = {
        ref: v
        for _, data in original_actions
        for ref, v in evidence_from({"ok": True, "data": data}).items()
    }
    for folder, ops in (
        (prior_store, deployed.get("candidate_searches", [])),
        (replay.folder, searches),
    ):
        for op in ops:
            obj = verified_object(folder, op["result_sha256"], repo, when)
            if obj.get("ok"):
                refs.update(evidence_from(obj))
    answer = deployed["answer"]
    keep_original = set(original["answer"]["evidence_refs"])
    removed = (
        {v["evidence"] for v in prior} - {v["evidence"] for v in files} - keep_original
    )
    ordered = [v["evidence"] for v in answer["duplicates"] + files] + [
        r for r in answer["evidence_refs"] if r not in removed
    ]
    new, _ = bounded_evidence(
        {**answer, "files": files, "evidence_refs": list(dict.fromkeys(ordered))}
    )
    checked, problems, dropped = check_finish({"as_of": when, **new}, refs, when, repo)
    if problems or dropped or checked != new:
        raise ValueError(
            "Historical repair suggestion failed the existing finish validator."
        )
    return {**output, "answer": new}
