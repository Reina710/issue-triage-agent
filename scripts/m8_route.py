"""Apply a frozen local label threshold and the repository's historical duplicate search."""

from math import isfinite

from m3_agent import LABELS
from m4_baselines import search_query


def retrieval(toolbox, initial):
    args = {"as_of": toolbox.as_of, "query": search_query(initial["title"], initial["body"]), "limit": 5}
    result = toolbox.call("search_issues", args)
    if result.get("ok") and (result["repo"] != toolbox.repository.repo or result["as_of"] != toolbox.as_of):
        raise ValueError("Historical search returned a different repository or time.")
    return result


def candidates(result):
    if not result.get("ok"):
        return []
    hits = result["data"]["hits"]
    if len(hits) > 5 or any(
        type(h.get("issue")) is not int or h["issue"] <= 0 or h.get("ref") != f"issue#{h['issue']}"
        for h in hits
    ):
        raise ValueError("Invalid historical issue evidence.")
    return [{"issue": h["issue"], "evidence": h["ref"]} for h in hits]


def accept_local(prediction, threshold, found):
    confidence = prediction["confidence"]
    if prediction["label"] not in LABELS or not isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("Invalid local classification.")
    if threshold is not None and (not isfinite(threshold) or not 0 <= threshold <= 1):
        raise ValueError("Invalid route threshold.")
    return (
        threshold is not None
        and confidence >= threshold
        and found.get("ok", False)
        and (prediction["label"] != "duplicate" or bool(candidates(found)))
    )


def local_answer(prediction, found):
    hits = candidates(found)
    return {
        "label": prediction["label"],
        "label_confidence": prediction["confidence"],
        "duplicates": hits,
        "evidence_refs": [h["evidence"] for h in hits],
    }


def route(prediction, threshold, find, full_agent):
    if threshold is None or prediction["confidence"] < threshold:
        return {"route": "agent", "result": full_agent()}
    found = find()
    if accept_local(prediction, threshold, found):
        return {"route": "local", "result": {"answer": local_answer(prediction, found)}}
    return {"route": "agent", "result": full_agent()}
