"""Enforce the published output schema after combining verified candidate and optional references."""

from m3_agent import FIELDS


def bounded_evidence(answer):
    limit = FIELDS["evidence_refs"]["maxItems"]
    refs = answer["evidence_refs"]
    if len(refs) <= limit:
        return answer, 0
    mandatory = list(
        dict.fromkeys(item["evidence"] for field in ("duplicates", "files") for item in answer[field])
    )
    if len(mandatory) > limit or not set(mandatory).issubset(refs):
        raise ValueError("The delivery schema cannot preserve the required candidate references.")
    ordered = list(dict.fromkeys([*mandatory, *refs]))
    kept = ordered[:limit]
    return {**answer, "evidence_refs": kept}, len(refs) - len(kept)
