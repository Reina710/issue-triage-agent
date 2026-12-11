"""Measure the extra repository link actually available on each development job's detail page."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m8_data import input_text
from m8_reference import case_path
from m9_similar import SimilarSearch
from repair_history_study import cases
from study_engine import ROOT
from m3_pilot import checksum


def run(data):
    protected = data / "retrieval-depth/protected"
    released_tag = load(protected / "run-contract.json")["hash"]
    archive = load(data / "m1/inputs/dev.json")
    gold = {f"{r['repo']}#{r['number']}": r for r in load(data / "m1/records/dev.json")}
    rows = {r["id"]: (g, input_text(r)) for g, r, _, _ in cases(data)}
    for k in load(data / "m1/manifests/dev.json"):
        rows.setdefault(k, ("additional", input_text(archive[k])))
    lookup = SimilarSearch(data / "named-file/detail", frozen=data / "m2")
    results = {}
    gains = []
    predictions = []
    try:
        for k, (g, initial) in sorted(rows.items()):
            repo, num = k.split("#")
            original = load(case_path(protected, g, k))
            if original["id"] != k or original["contract"] != released_tag:
                raise ValueError("Released product case differs.")
            files = original["new"]
            record = gold[k]
            paths = set(record["files_gold"] or [])
            reported = lookup.reported_source(
                {
                    "repo": repo,
                    "issue": int(num),
                    "created": record["created_at"],
                    **initial,
                },
                {
                    "source": "historical_rehearsal",
                    "answer": {"files": [{"path": p} for p in files]},
                },
            )
            add = reported["path"] if reported else None
            visible = files + ([add] if add else [])
            if (
                len(visible) > 5
                or len(set(visible)) != len(visible)
                or (
                    reported
                    and not reported["url"].startswith(
                        "https://github.com/"
                        + repo
                        + "/blob/"
                        + reported["commit"]
                        + "/"
                    )
                )
            ):
                raise ValueError(
                    "Detail link displaced an existing result or used an incorrect repository."
                )
            was = bool(paths.intersection(files))
            now = bool(paths.intersection(visible))
            s = results.setdefault(g, Counter())
            s.update(
                issues=1,
                scored=int(bool(paths)),
                automatic_hits=int(was),
                visible_hits=int(now),
                links_added=int(bool(add)),
                added_on_scored=int(bool(add and paths)),
                added_matches=int(add in paths),
            )
            if now and not was:
                gains.append(
                    {
                        "id": k,
                        "group": g,
                        "path": add,
                        "source": reported["url"],
                        "repair_prs": record["repair_prs"],
                    }
                )
            predictions.append([k, files, reported])
    finally:
        lookup.close()

    def total(field):
        return sum(s[field] for s in results.values())

    gates = {
        "reach": len(gains) >= 2,
        "precision": total("added_on_scored") > 0
        and total("added_matches") >= 0.5 * total("added_on_scored"),
        "workload": total("links_added") <= 0.12 * total("issues"),
    }
    return {
        "protocol_sha256": checksum(ROOT / "docs/reported-source-method.md"),
        "predictions_sha256": sha256(canonical(predictions)).hexdigest(),
        "groups": results,
        "gains": gains,
        "gates": gates,
        "development_passed": all(gates.values()),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["score", "verify"])
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    result = run(a.data)
    if a.mode == "score":
        write_json(a.report, result)
    elif load(a.report) != result:
        raise ValueError("The reported-source lookup no longer reproduces.")
    print("Human-visible source files", result["groups"], result["gates"])
