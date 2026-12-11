"""Build an earlier duplicate-only comparison from verified maintainer closure records."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path

from github_transport import history_open
from m1_github import COMMENTS, TIMELINE, TIMELINE_TYPES, GitHub, write_json
from m1_gold import DUPLICATE_STATEMENT, derive
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import read_rows
from study_engine import ROOT

END = "2026-01-01T00:00:00Z"
REPOS = ("pydantic/pydantic", "vitejs/vite")


def choose(rows):
    signals, controls = [], {}
    for row in rows.values():
        year = row["created"][:4]
        if year not in {"2023", "2024", "2025"} or row["body_since"] != row["created"]:
            continue
        closes = [(k, t) for t, k, _ in row["changes"] if t < END and k in {"ClosedEvent", "ReopenedEvent"}]
        if not closes or closes[-1][0] != "ClosedEvent":
            continue
        signal = any(
            k == "LabeledEvent" and "duplicate" in (v or "").lower() and t < END
            for t, k, v in row["changes"]
        ) or any(max(t, e) < END and DUPLICATE_STATEMENT.search(text) for t, e, text in row["comments"])
        if signal:
            signals.append(row["number"])
        else:
            controls.setdefault(year, []).append(row["number"])

    def seed(n):
        return sha256(f"earlier-similar-v1/{n}".encode()).digest()

    sampled = [n for group in controls.values() for n in sorted(group, key=seed)[:45]]
    signal_set = set(signals)
    return {n: n in signal_set for n in sorted([*signals, *sampled])}


class Targets:
    def __init__(self, rows):
        self.rows = rows

    def issue_metadata(self, repo, numbers):
        return {
            n: {"number": n, "createdAt": self.rows[n]["created"], "repository": {"nameWithOwner": repo}}
            for n in numbers
            if n in self.rows
        }


def collect(m2, out, *, end=END, select=None, filename="earlier-cases.json", verified_openings=None):
    if out.resolve().is_relative_to(ROOT) and not out.resolve().is_relative_to(ROOT / ".local"):
        raise ValueError("Use a private data directory.")
    api = GitHub(out / "github", history_open())
    dataset, sources = [], {}
    for repo in REPOS:
        history = m2 / "histories" / (repo.replace("/", "_") + ".jsonl")
        sources[repo] = checksum(history)
        rows = {r["number"]: r for r in read_rows(history)}
        selected = choose(rows) if select is None else select(repo, rows, api)
        owner, name = repo.split("/")
        targets = Targets(rows)
        for offset in range(0, len(selected), 18):
            batch = list(selected)[offset : offset + 18]
            # Both pages must use the same timeline filters as GitHub.complete.
            fields = (
                "id number createdAt closedAt lastEditedAt state "
                f"timelineItems(first:25,itemTypes:[{TIMELINE_TYPES}]){{{TIMELINE}}} "
                f"comments(first:10){{{COMMENTS}}}"
            )
            aliases = "\n".join(f"i{n}:issue(number:{n}){{{fields}}}" for n in batch)
            query = (
                "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){" + aliases + "}}"
            )
            items = api.graphql(query, owner=owner, name=name)["repository"]
            for n in batch:
                issue = items.get("i" + str(n))
                row = rows[n]
                if not issue or issue["number"] != n or issue["createdAt"] != row["created"]:
                    raise ValueError("Public issue identity differs from the frozen history.")
                if (
                    issue["state"] != "CLOSED"
                    or not issue["closedAt"]
                    or issue["closedAt"] >= end
                    or (issue["lastEditedAt"] and (repo, n) not in (verified_openings or {}))
                ):
                    continue
                events = []
                for e in api.complete(issue, "timelineItems"):
                    if e and e["__typename"] != "CrossReferencedEvent":
                        events.append({**e, "closer": None} if e["__typename"] == "ClosedEvent" else e)
                comments = [c for c in api.complete(issue, "comments") if c]
                mapping = {
                    k: [] for k in ("bug", "feature", "question", "docs", "duplicate", "invalid_or_wontfix")
                }
                mapping["duplicate"] = sorted(
                    {
                        e["label"]["name"]
                        for e in events
                        if e.get("label") and "duplicate" in e["label"]["name"].casefold()
                    }
                )
                g = derive(issue, repo, events, comments, mapping, end, targets)
                if g.get("missing_closure") or g["duplicate_ambiguous"]:
                    continue
                if not g["duplicate_gold"] and selected[n]:
                    continue
                times = {
                    x["id"]: max(x["createdAt"], x.get("lastEditedAt") or x["createdAt"])
                    for x in [*comments, *events]
                }
                dataset.append(
                    {
                        "id": f"{repo}#{n}",
                        "as_of": row["created"],
                        "gold": g["duplicate_gold"],
                        "evidence": g["duplicate_evidence"],
                        "closed": g["label_evidence"]["closed"],
                        "known_at": max(
                            issue["closedAt"], times.get(g["duplicate_evidence"], issue["closedAt"])
                        ),
                    }
                )
        print(repo, "verified cases", sum(r["id"].startswith(repo + "#") for r in dataset), flush=True)
    result = {
        "until": end,
        "histories": sources,
        "rows": dataset,
        "sha256": sha256(canonical(dataset)).hexdigest(),
    }
    write_json(out / filename, result)
    print("Earlier sample", dict(Counter("positive" if r["gold"] else "control" for r in dataset)))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m2-dir", required=True, type=Path)
    p.add_argument("--work-dir", required=True, type=Path)
    a = p.parse_args()
    collect(a.m2_dir, a.work_dir)
