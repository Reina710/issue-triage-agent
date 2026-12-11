"""Deliver a shorter grounded file shortlist only when the Agent left it empty."""

from delivery import bounded_evidence


def cap_added_files(original, enhanced, limit):
    if original["files"] or len(enhanced["files"]) <= limit:
        return enhanced
    files = enhanced["files"][:limit]
    kept = {item["evidence"] for item in files}
    omitted = {item["evidence"] for item in enhanced["files"][limit:]} - kept
    refs = [ref for ref in enhanced["evidence_refs"] if ref not in omitted]
    ordered = list(dict.fromkeys([*refs, *original["evidence_refs"]]))
    updated, _ = bounded_evidence({**enhanced, "files": files, "evidence_refs": ordered})
    return updated
