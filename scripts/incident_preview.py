"""Apply a verified first-pass vote to a matching historical dashboard query."""

from hashlib import sha256

from incident_order import rerank
from m1_probe import load
from m2_tools import canonical
from m8_data import input_text
from study_engine import ROOT


def fingerprint(key, when, initial, rows):
    return sha256(
        canonical([key, when, input_text(initial), [r["issue"] for r in rows[:5]]])
    ).hexdigest()


def preview_data(folder):
    report = load(ROOT / "docs/incident-order-results.json")
    votes = load(folder / "incident-judge/manual-preview.json")
    if (
        not report["preview_eligible"]
        or sha256(canonical(votes)).hexdigest() != report["preview_sha256"]
    ):
        raise ValueError("Historical preview differs from the verified comparison.")
    return votes


def preview_ranking(job, result, ranked, votes):
    if not votes or result.get("source") != "historical_rehearsal":
        return ranked
    key = f"{job['repo']}#{job['issue']}"
    item = votes.get(key)
    if not item or fingerprint(key, job["created"], job, ranked) != item["input"]:
        return ranked
    vote = item["vote"]
    ordered = rerank(ranked, vote)
    if ordered == ranked or ordered[0]["issue"] != vote["issue"]:
        return ranked
    evidence = {
        "original_position": vote["rank"],
        "incoming": vote["new_quote"],
        "previous": vote["old_quote"],
    }
    return [{**ordered[0], "incident_comparison": evidence}, *ordered[1:]]
