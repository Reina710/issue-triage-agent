"""Fill vacant file slots with verified historical results while preserving the delivered prefix."""

from delivery import bounded_evidence
from m3_agent import check_finish, evidence_from
from repair_delivery import supplement
from triage_candidates import verified_actions, verified_object


def fill_slots(prior, candidates):
    files = list(prior)
    seen = {f["path"] for f in prior}
    for item in candidates:
        if len(files) >= 2:
            break
        if item["path"] not in seen:
            files.append(item)
            seen.add(item["path"])
    return files


def backfill(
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
    prior = deployed["answer"]["files"]
    if len(prior) >= 2:
        return deployed
    proposed = supplement(
        original,
        deployed,
        box,
        initial,
        index,
        replay,
        original_store,
        prior_store,
        deadline,
    )
    files = fill_slots(prior, proposed["answer"]["files"])
    if files == prior:
        return {**proposed, "answer": deployed["answer"]}
    when, repo = box.as_of, box.repository.repo
    original_actions = verified_actions(original, original_store, repo, when)
    refs = {
        ref: v
        for _, data in original_actions
        for ref, v in evidence_from({"ok": True, "data": data}).items()
    }
    previous = deployed.get("candidate_searches", [])
    new = proposed.get("candidate_searches", [])[len(previous) :]
    for folder, ops in ((prior_store, previous), (replay.folder, new)):
        for op in ops:
            obj = verified_object(folder, op["result_sha256"], repo, when)
            if obj.get("ok"):
                refs.update(evidence_from(obj))
    old = deployed["answer"]
    ordered = [f["evidence"] for f in old["duplicates"] + files] + old["evidence_refs"]
    answer, _ = bounded_evidence(
        {**old, "files": files, "evidence_refs": list(dict.fromkeys(ordered))}
    )
    checked, errors, dropped = check_finish({"as_of": when, **answer}, refs, when, repo)
    if errors or dropped or checked != answer:
        raise ValueError("Historical backfill failed final evidence validation.")
    return {**proposed, "answer": answer}
