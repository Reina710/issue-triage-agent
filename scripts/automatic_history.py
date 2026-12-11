"""Collect verified older training pairs and a separate native-closure audit outside existing cohorts."""

import argparse
from hashlib import sha256
from pathlib import Path

from m1_gold import DUPLICATE_STATEMENT
from m1_probe import load
from similar_history_sample import collect


def closed(row, cutoff):
    events = [
        kind
        for time, kind, _ in row["changes"]
        if time < cutoff and kind in {"ClosedEvent", "ReopenedEvent"}
    ]
    return (
        row["created"] == row["body_since"]
        and bool(events)
        and events[-1] == "ClosedEvent"
    )


def select_cases(repo, ids, signals, cap, tag):
    def key(n):
        return sha256(f"automatic-duplicate/{tag}/{repo}#{n}".encode()).digest()

    controls = sorted(set(ids) - signals, key=key)[:cap]
    return {n: n in signals for n in sorted(signals | set(controls))}


def train_select(repo, rows, _api):
    cutoff = "2023-01-01T00:00:00Z"
    ids = [n for n, r in rows.items() if r["created"] < cutoff and closed(r, cutoff)]
    marked = {
        n
        for n in ids
        if any(
            k == "LabeledEvent"
            and "duplicate" in (label or "").casefold()
            and t < cutoff
            for t, k, label in rows[n]["changes"]
        )
        or any(
            max(t, e) < cutoff and DUPLICATE_STATEMENT.search(c)
            for t, e, c in rows[n]["comments"]
        )
    }
    return select_cases(repo, ids, marked, 90, "training")


def audit_selector(used, end):
    def select(repo, rows, api):
        ids = sorted(
            n
            for n, r in rows.items()
            if "2024" <= r["created"] < end
            and closed(r, end)
            and f"{repo}#{n}" not in used
        )
        owner, name = repo.split("/")
        marked = set()
        for start in range(0, len(ids), 75):
            batch = ids[start : start + 75]
            fields = " ".join(
                f"i{n}:issue(number:{n}){{number stateReason}}" for n in batch
            )
            q = (
                "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
                + fields
                + "}}"
            )
            found = api.graphql(q, owner=owner, name=name)["repository"]
            for n in batch:
                v = found.get(f"i{n}")
                if v and v["number"] == n and v["stateReason"] == "DUPLICATE":
                    marked.add(n)
        print(
            repo,
            "previously unsampled closed reports",
            len(ids),
            "native duplicate markers",
            len(marked),
            flush=True,
        )
        return select_cases(repo, ids, marked, 60, "new-native-audit")

    return select


def registered_ids(data):
    prior = load(data / "similar-reports/earlier-cases.json")["rows"]
    used = {v["id"] for v in prior}
    used.update(
        v["id"].split("#")[0] + "#" + str(v["gold"]) for v in prior if v["gold"]
    )

    # Read IDs only for sealed/probe manifests. Never open their answers or reports.
    def walk(v):
        if isinstance(v, str) and "#" in v:
            used.add(v)
        elif isinstance(v, list):
            for item in v:
                walk(item)
        elif isinstance(v, dict):
            for item in v.values():
                walk(item)

    for path in (data / "m1/manifests").glob("*.json"):
        walk(load(path))
    for v in load(data / "m1/records/dev.json"):
        used.add(f"{v['repo']}#{v['number']}")
        if v.get("duplicate_gold"):
            used.add(f"{v['repo']}#{v['duplicate_gold']}")
    return used


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["early", "new_audit"])
    p.add_argument("--data", required=True, type=Path)
    a = p.parse_args()
    end = (
        "2023-01-01T00:00:00Z"
        if a.phase == "early"
        else load(Path(__file__).resolve().parents[1] / "configs/similar-reports.json")[
            "dev_end"
        ]
    )
    callback = (
        train_select
        if a.phase == "early"
        else audit_selector(registered_ids(a.data), end)
    )
    collect(
        a.data / "m2",
        a.data / "duplicate-decision",
        end=end,
        select=callback,
        filename=a.phase + ".json",
    )
