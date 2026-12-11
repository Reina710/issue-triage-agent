"""Select a duplicate evidence threshold using only the development issues outside the comparison panel."""

import argparse
from hashlib import sha256
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import split_dev
from m8_reference import case_path
from study_engine import ROOT
from study_report import read_result
from triage_candidates import duplicate_scores, eligible, select_duplicates, verified_actions, verified_object


def fit(m1, m5, retest, m8):
    manifest, inputs_file = m1 / "manifests/dev.json", m1 / "inputs/dev.json"
    locks = load(ROOT / "docs/m8-preregistration.json")["locks"]["development"]
    if checksum(manifest) != locks["parent_dev_sha256"] or checksum(inputs_file) != locks["initial_inputs_sha256"]:
        raise ValueError("Development corpus differs.")
    inputs = load(inputs_file)
    records = {f"{r['repo']}#{r['number']}": r for r in load(m1 / "records/dev.json")}
    tune, compare, purged = split_dev(load(manifest), records, inputs, load(ROOT / "configs/cascade.json"))
    if compare != {r["id"] for r in load(ROOT / "docs/m8-calibration.json")["comparison"]["issues"]}:
        raise ValueError("Unexpected overlap with the comparison panel.")
    cases = []
    for key in sorted(tune):
        row = records[key]
        repo, when = row["repo"], row["created_at"]
        raw = read_result(m5, "Agent", key)
        answer = raw["answer"]
        ranked = None
        if eligible(raw):
            replay = (retest if raw.get("reused_pilot") else m5) / "replay"
            actions = verified_actions(raw, replay, repo, when)
            b2 = load(case_path(m5, "B2", key))
            found = verified_object(m5 / "replay", b2["tools"][0]["result_sha256"], repo, when)
            ranked = duplicate_scores(actions, found["data"], inputs[key], repo, row["number"], when)
        target = row["duplicate_gold"]
        negative = not target and not row["duplicate_ambiguous"] and row["label_gold"] != "duplicate"
        cases.append((ranked, answer, target, negative))
    negatives = sum(n for _, _, _, n in cases)
    grid = []
    for add in (1.25, 1.4, 1.55, 1.7, 1.85, 2.0, 2.15, 2.3):
        for keep in (0.0, 0.5, 0.85, 1.15):
            gains = losses = delta_neg = 0
            for ranked, answer, target, neg in cases:
                original = answer["duplicates"]
                updated = original if ranked is None else select_duplicates(original, answer["label"], ranked, add, keep)
                old = any(x["issue"] == target for x in original)
                new = any(x["issue"] == target for x in updated)
                gains += new and not old
                losses += old and not new
                delta_neg += (bool(updated) - bool(original)) if neg else 0
            grid.append({"add": add, "keep": keep, "gains": gains, "losses": losses, "net_negatives": delta_neg})
    eligible_rows = [r for r in grid if r["net_negatives"] <= negatives * 0.02 and not r["losses"]]
    winner = max(eligible_rows, key=lambda r: (r["gains"], -r["net_negatives"], r["add"], -r["keep"]), default=None)
    return {"tune_n": len(tune), "purged": len(purged), "comparison_n": len(compare),
            "tune_keys_sha256": sha256(canonical(sorted(tune))).hexdigest(),
            "negatives": negatives, "positives": sum(bool(t) for _, _, t, _ in cases),
            "threshold_grid": grid, "selected": winner}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("m1", "m5", "retest", "m8"):
        p.add_argument("--" + n + "-dir", type=Path, required=True)
    p.add_argument("--output", required=True, type=Path)
    a = p.parse_args()
    result = fit(a.m1_dir, a.m5_dir, a.retest_dir, a.m8_dir)
    write_json(a.output, result)
    print("Selected", result["selected"])
