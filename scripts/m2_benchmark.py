"""Run the historical search tool on all frozen dev duplicate positives."""

import argparse
import json
from hashlib import file_digest, sha256
from pathlib import Path
from random import Random
from statistics import mean, quantiles

from m1_probe import hit_rate_intervals, load
from m2_embeddings import REVISION, Encoder
from m2_tools import Repository, Tools

ROOT = Path(__file__).resolve().parents[1]


def summary(ranks, in_view, seed):
    hits = [rank > 0 for rank in ranks]
    reciprocal = [1 / rank if rank else 0 for rank in ranks]
    rng = Random(seed)
    cuts = quantiles(
        [mean(rng.choices(reciprocal, k=len(ranks))) for _ in range(10_000)], n=40, method="inclusive"
    )
    return {
        "positives": len(ranks),
        "gold_in_history": in_view,
        "hits_at_5": sum(hits),
        "recall_at_5": round(mean(hits), 6),
        **hit_rate_intervals(hits, seed),
        "mrr_at_5": round(mean(reciprocal), 6),
        "mrr_issue_bootstrap_95": [round(cuts[0], 6), round(cuts[-1], 6)],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--m1-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    config = load(ROOT / "configs/experiment.json")
    manifest_file = args.m1_dir / "manifests/dev.json"
    if sha256(manifest_file.read_bytes()).hexdigest() != load(ROOT / "docs/m1-sha256.json")["dev"]:
        raise ValueError("The frozen dev manifest changed.")
    dev = set(load(manifest_file))
    inputs = load(args.m1_dir / "inputs/dev.json")
    rows = load(args.m1_dir / "records/dev.json")
    encoder = Encoder(args.data_dir / "bge")
    result = {"embedding_revision": REVISION, "repositories": {}}
    all_ranks = []
    available = 0
    for repo in config["repositories"]["main"]:
        repository = Repository.load(args.data_dir, repo, encoder)
        subset = [r for r in rows if r["repo"] == repo and f"{repo}#{r['number']}" in dev]
        positives = [r for r in subset if r["duplicate_gold"]]
        ranks = []
        in_view = 0
        for row in positives:
            as_of = row["created_at"]
            key = f"{repo}#{row['number']}"
            query = inputs[key]["title"].strip()[:220]
            response = Tools(repository, as_of).call(
                "search_issues", {"as_of": as_of, "query": query, "limit": 5}
            )
            if not response["ok"]:
                raise RuntimeError(f"Search failed in the dev benchmark: {response['error']['code']}")
            ranked = [item["issue"] for item in response["data"]["hits"]]
            gold = row["duplicate_gold"]
            ranks.append(ranked.index(gold) + 1 if gold in ranked else 0)
            in_view += repository.issues.view(gold, as_of) is not None
        snapshots = 0
        for row in subset:
            try:
                repository.snapshots.revision(row["created_at"])
            except LookupError:
                continue
            snapshots += 1
        result["repositories"][repo] = {
            **summary(ranks, in_view, repo),
            "history_issues": len(repository.issues.rows),
            "title_vectors_sha256": sha256(repository.issues.vectors.astype("<f4", copy=False).tobytes()).hexdigest(),
            "dev_issues": len(subset),
            "dev_with_branch_event": snapshots,
        }
        slug = repo.replace("/", "_")
        for field, path in (
            ("history_sha256", args.data_dir / "histories" / f"{slug}.jsonl"),
            ("activity_sha256", args.data_dir / "activity" / f"{slug}.json"),
        ):
            with path.open("rb") as stream:
                result["repositories"][repo][field] = file_digest(stream, "sha256").hexdigest()
        all_ranks.extend(ranks)
        available += in_view
    result["combined"] = summary(all_ranks, available, config["data"]["seed"] + ":m2")
    encoder.close()
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8", newline="\n")
    print(text)


if __name__ == "__main__":
    main()
