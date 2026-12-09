"""Collect and split historical issues, keeping heldout manifests local."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path

from m1_github import GitHub, ISSUE_TEXTS, write_json
from m1_gold import derive
from model_identity import verify_model_window


ROOT = Path(__file__).resolve().parents[1]


def key(record):
    return f"{record['repo']}#{record['number']}"


def time(value):
    return datetime.fromisoformat(value)


def ranked(rows, seed):
    return sorted(rows, key=lambda row: sha256(f"{seed}:{key(row)}".encode()).digest())


def collect(github, repo, begin, end, mapping):
    seen = set()
    for page in github.issue_pages(repo, begin, end):
        for issue in page:
            if issue["number"] in seen:
                raise RuntimeError(f"GitHub pagination repeated an issue in {repo}")
            seen.add(issue["number"])
            yield derive(
                issue, repo, list(github.complete(issue, "timelineItems")),
                github.complete(issue, "comments"), mapping, end, github,
            )


def match_duplicates(positives, rows):
    candidates = {}
    for row in rows:
        topic = row.get("topic_at_close")
        if topic and not row["duplicate_gold"] and not row["duplicate_ambiguous"]:
            candidates.setdefault(topic, []).append(row)
    output = []
    used = set()
    for positive in sorted(positives, key=lambda row: row["created_at"]):
        anchor = time(positive["created_at"])
        choices = [
            row for row in candidates.get(positive["topic_at_close"], [])
            if key(row) not in used and abs(time(row["created_at"]) - anchor) <= timedelta(days=30)
        ]
        negative = min(
            choices, default=None,
            key=lambda row: (abs(time(row["created_at"]) - anchor), row["number"]),
        )
        if negative:
            used.add(key(negative))
        output.append({"positive": key(positive), "negative": key(negative) if negative else None})
    return output


def task_split(rows, settings, seed, cross_repo):
    usable = [
        row for row in rows if row["unchanged_body"] and not row.get("missing_closure")
    ]
    label_pool = [row for row in usable if row["label_gold"]]
    label_target = settings["heldout_repo_min_unique"] if cross_repo else settings["label_min"]
    labels = ranked(label_pool, f"{seed}:labels")[:label_target]
    positives = [row for row in usable if row["duplicate_gold"]]
    files = [row for row in usable if row["files_gold"]]
    pairs = match_duplicates(positives, usable)
    count = Counter(row["label_gold"] for row in labels)
    available = {
        "closed": len(rows),
        "with_initial_body": len(usable),
        "missing_closure": sum(row.get("missing_closure", False) for row in rows),
        "label_available": len(label_pool),
        "label_selected": len(labels),
        "label_gold_counts": dict(count),
        "macro_f1_excluded": sorted(
            label for label in settings["labels"] if count[label] < settings["macro_f1_min_gold"]
        ),
        "duplicate_signaled": sum(row["label_gold"] == "duplicate" for row in usable),
        "duplicate_positive": len(positives),
        "duplicate_matched_negative": sum(pair["negative"] is not None for pair in pairs),
        "files_available": len(files),
        "merged_repairs": sum(bool(row["repair_prs"]) for row in usable),
    }
    manifest = {
        "label": [key(row) for row in labels],
        "duplicate": pairs,
        "files": sorted(map(key, files)),
    }
    unique = set(manifest["label"]) | set(manifest["files"])
    unique.update(row["positive"] for row in pairs)
    unique.update(row["negative"] for row in pairs if row["negative"])
    available["unique_selected"] = len(unique)
    available["descriptive_only"] = [
        task for task, found, threshold in (
            ("label", len(labels), settings["label_min"]),
            ("duplicate", available["duplicate_matched_negative"], settings["duplicate_min"]),
            ("files", len(files), settings["file_min"]),
            ("repo_size", len(unique), settings["heldout_repo_min_unique"] if cross_repo else 0),
        )
        if found < threshold
    ]
    return manifest, available


def time_probe(by_repo, main, settings):
    each, remainder = divmod(settings["time_probe"], len(main))
    pools = {
        repo: ranked(by_repo[repo], f"{settings['seed']}:time_probe")
        for repo in main
    }
    chosen = [row for index, pool in enumerate(pools.values()) for row in pool[:each + (index < remainder)]]
    chosen_keys = {key(row) for row in chosen}
    if len(chosen) < settings["time_probe"]:
        unused = [row for pool in pools.values() for row in pool if key(row) not in chosen_keys]
        chosen.extend(ranked(unused, f"{settings['seed']}:time_fallback")[:settings["time_probe"] - len(chosen)])
    return chosen


def manifest_file(output, name, manifest):
    path = output / f"{name}.json"
    write_json(path, manifest)
    return sha256(path.read_bytes()).hexdigest()


def read_inputs(github, rows):
    inputs = {}
    for start in range(0, len(rows), 20):
        batch = rows[start:start + 20]
        texts = github.graphql(ISSUE_TEXTS, ids=[row["node_id"] for row in batch])["nodes"]
        for row, data in zip(batch, texts, strict=True):
            if not data or data["id"] != row["node_id"] or data["lastEditedAt"]:
                raise RuntimeError("A dev issue body changed; use a fresh cache before rebuilding.")
            inputs[key(row)] = {"title": row["initial_title"] or data["title"], "body": data["body"]}
    return inputs


def export_audit(output, inputs, rows):
    records = [
        {
            "issue": key(row), **inputs[key(row)], "candidate_files": "\n".join(row["files_gold"] or ()),
            "category": "", "is_duplicate": "", "files_reasonable": "", "needs_info": "",
        }
        for row in rows
    ]
    write_json(output / "author-audit.json", records)
    with (output / "author-audit.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]))
        writer.writeheader()
        for row in records:
            writer.writerow({
                name: "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                for name, value in row.items()
            })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".local/m1")
    parser.add_argument("--mode", choices=("availability", "build"), default="availability")
    args = parser.parse_args()
    output = args.output.resolve()
    if output == ROOT or ROOT in output.parents and ".local" not in output.relative_to(ROOT).parts:
        parser.error("Repository outputs must be under .local; use an external path for private data.")
    config = json.loads((ROOT / "configs/experiment.json").read_text(encoding="utf-8"))
    verify_model_window(config)
    map_config = json.loads((ROOT / "configs/label_map/selected.json").read_text(encoding="utf-8"))
    settings = {**config["data"], "labels": map_config["labels"]}
    main_repos = config["repositories"]["main"]
    cross_repo = config["repositories"]["heldout_repo"]
    github = GitHub(output / "github")
    by_repo = {}
    for repo in (*main_repos, cross_repo):
        rows = list(collect(
            github, repo, settings["heldout_from"], settings["freeze_at"],
            map_config["repositories"][repo],
        ))
        by_repo[repo] = rows
        print(f"{repo}: audited {len(rows)} closed issues in time window", flush=True)

    probes = time_probe(by_repo, main_repos, settings)
    probe_keys = set(map(key, probes))
    report = {"window": [settings["heldout_from"], settings["freeze_at"]], "repositories": {}}
    manifests = {}
    for repo, full in by_repo.items():
        rows = [row for row in full if key(row) not in probe_keys]
        manifest, available = task_split(rows, settings, f"{settings['seed']}:{repo}", repo == cross_repo)
        manifests[repo] = manifest
        report["repositories"][repo] = {**available, "withheld_for_time_probe": len(full) - len(rows)}
    write_json(output / "availability.json", report)
    if args.mode == "availability":
        print(json.dumps(report, indent=2), flush=True)
        return

    dev = []
    for repo in main_repos:
        dev.extend(collect(
            github, repo, settings["dev_from"], settings["heldout_from"],
            map_config["repositories"][repo],
        ))
        write_json(output / "commits" / f"{repo.replace('/', '_')}.json", github.commit_history(
            repo, settings["dev_from"], settings["freeze_at"]
        ))
        print(f"dev: {len(dev)} audited issues after {repo}", flush=True)
    eligible_dev = [row for row in dev if row["unchanged_body"] and not row.get("missing_closure")]
    review_pool = ranked(eligible_dev, f"{settings['seed']}:author_review")
    run_pool = ranked(eligible_dev, f"{settings['seed']}:experiments")
    audit = review_pool[:settings["dev_audit"]]
    pilot_size = config["budget"]["post_m3_pilot_issues"]
    pilot = run_pool[:pilot_size]
    ablation = run_pool[pilot_size:pilot_size + settings["dev_ablation"]]
    dev_probe = ranked(eligible_dev, f"{settings['seed']}:dev_probe")[:settings["dev_probe"]]
    hashes = {}
    for name, content in {
        "heldout_time": {repo: manifests[repo] for repo in main_repos},
        "heldout_repo": manifests[cross_repo],
        "time_probe": sorted(probe_keys),
        "dev_probe": sorted(map(key, dev_probe)),
        "dev": sorted(map(key, eligible_dev)),
        "dev_ablation": sorted(map(key, ablation)),
        "dev_pilot": sorted(map(key, pilot)),
        "dev_author_audit": sorted(map(key, audit)),
    }.items():
        hashes[name] = manifest_file(output / "manifests", name, content)
    write_json(output / "manifest-sha256.json", hashes)
    write_json(output / "records" / "dev.json", dev)
    for repo, rows in by_repo.items():
        write_json(output / "records" / f"{repo.replace('/', '_')}.json", rows)
    write_json(output / "dev-summary.json", {
        "all": len(dev), "eligible": len(eligible_dev),
        "label_counts": dict(Counter(row["label_gold"] or "unmapped" for row in eligible_dev)),
        "duplicate_positive": sum(row["duplicate_gold"] is not None for row in eligible_dev),
        "files": sum(bool(row["files_gold"]) for row in eligible_dev),
        "audit": len(audit), "ablation": len(ablation), "pilot": len(pilot),
        "dev_probe": len(dev_probe), "time_probe": len(probes),
    })
    inputs = read_inputs(github, eligible_dev)
    write_json(output / "inputs" / "dev.json", inputs)
    if audit:
        export_audit(output, inputs, audit)


if __name__ == "__main__":
    main()
