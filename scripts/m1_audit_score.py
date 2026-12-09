"""Score completed independent dev annotations against the frozen gold."""

import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path


def agreement(pairs):
    if not pairs:
        return {"n": 0, "agreement": None, "kappa": None}
    count = len(pairs)
    observed = sum(left == right for left, right in pairs) / count
    predicted = Counter(left for left, _ in pairs)
    observed_gold = Counter(right for _, right in pairs)
    expected = sum(n * observed_gold[label] for label, n in predicted.items()) / count**2
    return {
        "n": count, "agreement": observed,
        "kappa": (observed - expected) / (1 - expected) if expected != 1 else None,
    }


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def binary(value, field):
    valid = {"yes": True, "no": False, "na": None}
    if value.casefold() not in valid:
        raise ValueError(f"{field} requires yes, no, or na")
    return valid[value.casefold()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    folder = args.data_dir
    manifest = folder / "manifests/dev_author_audit.json"
    expected = load(folder / "manifest-sha256.json")["dev_author_audit"]
    if sha256(manifest.read_bytes()).hexdigest() != expected:
        raise ValueError("The audit manifest differs from its committed digest.")
    keys = set(load(manifest))
    labels = load(Path(__file__).resolve().parents[1] / "configs/label_map/selected.json")["labels"]
    gold = {f"{row['repo']}#{row['number']}": row for row in load(folder / "records/dev.json")}
    pending = set(keys)
    label_pairs, duplicate_pairs = [], []
    files, needs_info = Counter(), Counter()
    with args.annotations.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            issue = row["issue"]
            if issue not in pending:
                raise ValueError(f"Unexpected or repeated issue key: {issue}")
            pending.remove(issue)
            category = row["category"].strip()
            if category not in {*labels, "na"}:
                raise ValueError(f"Invalid category for {issue}")
            duplicate = binary(row["is_duplicate"].strip(), "is_duplicate")
            reasonable = binary(row["files_reasonable"].strip(), "files_reasonable")
            info = binary(row["needs_info"].strip(), "needs_info")
            reference = gold[issue]
            if category != "na" and reference["label_gold"]:
                label_pairs.append((category, reference["label_gold"]))
            if duplicate is not None and not reference["duplicate_ambiguous"]:
                duplicate_pairs.append((duplicate, reference["duplicate_gold"] is not None))
            if reference["files_gold"] and reasonable is not None:
                files["yes" if reasonable else "no"] += 1
            if info is not None:
                needs_info["yes" if info else "no"] += 1
    if pending:
        raise ValueError(f"The annotation file is missing {len(pending)} assigned issues.")
    print(json.dumps({
        "annotated": len(keys), "label": agreement(label_pairs),
        "duplicate": agreement(duplicate_pairs),
        "candidate_files_reasonable": files, "needs_info_author_gold": needs_info,
    }, indent=2))


if __name__ == "__main__":
    main()
