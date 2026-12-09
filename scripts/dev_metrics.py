"""Score completed runs for a verified dev manifest without opening a holdout."""

import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import mean, quantiles

from m1_probe import hit_rate_intervals, load

ROOT = Path(__file__).resolve().parents[1]


def binary(values, seed):
    if not values:
        return {"n": 0, "hits": 0, "rate": None}
    return {
        "n": len(values),
        "hits": sum(values),
        "rate": round(mean(values), 6),
        **hit_rate_intervals(values, seed),
    }


def interval(values, seed):
    if not values:
        return None
    rng = Random(seed)
    cuts = quantiles(
        [sum(rng.choices(values, k=len(values))) / len(values) for _ in range(10_000)],
        n=40,
        method="inclusive",
    )
    return [round(cuts[0], 6), round(cuts[-1], 6)]


def score(pairs, labels, min_support, seed, human=None):
    human = human or {}
    confusion = Counter()
    ranks = []
    negative = []
    paths = []
    needs = []
    for key, row, result in pairs:
        answer = result["answer"]
        if row["label_gold"]:
            confusion[row["label_gold"], answer["label"]] += 1
        candidates = [x["issue"] for x in answer["duplicates"][:5]]
        if row["duplicate_gold"]:
            target = row["duplicate_gold"]
            ranks.append(candidates.index(target) + 1 if target in candidates else 0)
        elif not row["duplicate_ambiguous"] and row["label_gold"] != "duplicate":
            negative.append(bool(candidates))
        if row["files_gold"]:
            paths.append(bool(set(row["files_gold"]) & {x["path"] for x in answer["files"][:5]}))
        if human.get(key) in {"yes", "no"}:
            needs.append(answer["needs_info"] == (human[key] == "yes"))
    classes = {}
    macro = []
    for label in labels:
        tp = confusion[label, label]
        n = sum(v for (gold, _), v in confusion.items() if gold == label)
        predicted = sum(v for (_, out), v in confusion.items() if out == label)
        f1 = 2 * tp / (n + predicted) if n + predicted else None
        classes[label] = {
            "gold": n,
            "predicted": predicted,
            "precision": round(tp / predicted, 6) if predicted else None,
            "recall": round(tp / n, 6) if n else None,
            "f1": round(f1, 6) if f1 is not None else None,
            "in_macro": n >= min_support,
        }
        if n >= min_support:
            macro.append(f1)
    reciprocal = [1 / r if r else 0 for r in ranks]
    results = [result for _, _, result in pairs]
    times = [r["elapsed_seconds"] for r in results if r["elapsed_seconds"] is not None]
    return {
        "n": len(results),
        "label": {"macro_f1": round(mean(macro), 6) if macro else None, "classes": classes},
        "duplicate_recall_at_5": binary([r > 0 for r in ranks], seed + ":dup"),
        "mrr_at_5": round(mean(reciprocal), 6) if ranks else None,
        "mrr_issue_bootstrap_95": interval(reciprocal, seed + ":mrr"),
        "duplicate_false_positive_rate": binary(negative, seed + ":negative"),
        "file_hit_at_5": binary(paths, seed + ":files"),
        "needs_info_agreement": binary(needs, seed + ":needs"),
        "mean_cny_ceiling": round(mean(r["cny_ceiling"] for r in results), 8),
        "mean_seconds": round(mean(times), 3) if times else None,
        "observed_time_n": len(times),
        "mean_model_calls": round(mean(r.get("rounds", len(r.get("trace", []))) for r in results), 3),
        "budget_exhausted": binary([r["budget_exhausted"] for r in results], seed + ":budget"),
        "ungrounded": binary([r["ungrounded"] > 0 for r in results], seed + ":ungrounded"),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m1-dir", type=Path, required=True)
    p.add_argument("--result-dir", type=Path, required=True)
    p.add_argument("--partition", choices=["dev", "dev_ablation", "dev_pilot"], default="dev")
    p.add_argument("--author-csv", type=Path)
    p.add_argument("--output", type=Path)
    a = p.parse_args()
    cfg = load(ROOT / "configs/experiment.json")
    hashes = load(ROOT / "docs/m1-sha256.json")
    path = a.m1_dir / "manifests" / f"{a.partition}.json"
    if sha256(path.read_bytes()).hexdigest() != hashes[a.partition]:
        raise ValueError("Unknown dev partition.")
    ids = load(path)
    records = {f"{r['repo']}#{r['number']}": r for r in load(a.m1_dir / "records/dev.json")}
    human = {}
    if a.author_csv:
        audit = a.m1_dir / "manifests/dev_author_audit.json"
        if sha256(audit.read_bytes()).hexdigest() != hashes["dev_author_audit"]:
            raise ValueError("Unknown human audit partition.")
        with a.author_csv.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if {r["issue"] for r in rows} != set(load(audit)) or len(rows) != len(load(audit)):
            raise ValueError("Invalid author audit membership.")
        human = {r["issue"]: r["needs_info"].strip().lower() for r in rows}
        if any(v not in {"yes", "no", "na"} for v in human.values()):
            raise ValueError("The author audit is incomplete.")
    pairs = [(key, records[key], load(a.result_dir / (key.replace("/", "_") + ".json"))) for key in ids]
    labels = load(ROOT / "configs/label_map/selected.json")["labels"]
    data = score(pairs, labels, cfg["data"]["macro_f1_min_gold"], cfg["data"]["seed"], human)
    data["partition"] = a.partition
    data["manifest_sha256"] = hashes[a.partition]
    if a.output:
        a.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: data[k] for k in ("partition", "n", "mrr_at_5", "mean_cny_ceiling")}, indent=2))


if __name__ == "__main__":
    main()
