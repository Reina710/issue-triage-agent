"""Keep a conflicting duplicate suggestion available to a maintainer without automatically flagging it."""

from m3_agent import check_finish
from triage_candidates import eligible


def separate_review(raw, refs, when, repo):
    answer = raw["answer"]
    proposed = answer["duplicates"]
    if not proposed or answer["label"] == "duplicate" or not eligible(raw):
        return answer, []
    for item in proposed:
        if refs.get(item["evidence"]) != (item["issue"], None):
            raise ValueError("A review candidate belongs to a different evidence object.")
    moved_refs = {entry["evidence"] for entry in proposed}
    candidate = {
        **answer,
        "duplicates": [],
        "evidence_refs": [ref for ref in answer["evidence_refs"] if ref not in moved_refs],
        "reply_draft": "A maintainer can compare the related reports during triage.",
    }
    clean, problems, removed = check_finish({"as_of": when, **candidate}, refs, when, repo)
    if problems or removed:
        raise ValueError("A review handoff failed the existing finish validator.")
    return clean, list(proposed)
