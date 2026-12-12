"""Recover opening-event text for an independent cohort of previously edited GitHub issues."""

import argparse
import json
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from automatic_history import registered_ids
from duplicate_pair_study import group_data
from m1_github import write_json
from m1_gold import DUPLICATE_STATEMENT
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import read_rows
from similar_history_sample import collect
from study_engine import ROOT


START = "2024-01-01T00:00:00Z"


def used_cases(data):
    existing, _, _ = group_data(data, True)
    used = registered_ids(data) | set(existing)
    for key, row in existing.items():
        if row["gold"]:
            used.add(key.split("#")[0] + "#" + str(row["gold"]))
    for f in ("early.json", "new_audit.json"):
        for row in load(data / "duplicate-decision" / f)["rows"]:
            used.add(row["id"])
            if row["gold"]:
                used.add(row["id"].split("#")[0] + "#" + str(row["gold"]))
    used.update(
        r["id"]
        for r in load(data / "named-file/independent/predictions.json")["predictions"]
    )
    return used


def opening_batch(repo, ids):
    if repo not in {"pydantic/pydantic", "vitejs/vite"} or not all(
        type(n) is int and n > 0 for n in ids
    ):
        raise ValueError("Invalid public event selection.")
    numbers = ",".join(map(str, ids))
    q = (
        f"SELECT number,title,substringUTF8(body,1,5000) AS body,created_at FROM github.github_events "
        f"WHERE repo_name='{repo}' AND event_type='IssuesEvent' AND action='opened' AND number IN ({numbers}) "
        "ORDER BY number,created_at FORMAT JSONEachRow"
    )
    url = "https://sql-clickhouse.clickhouse.com/?" + urlencode(
        {"user": "demo", "query": q}
    )
    with urlopen(
        Request(url, headers={"User-Agent": "IssueTriage historical opening text"}),
        timeout=45,
    ) as res:
        return [json.loads(line) for line in res]


def marked_before(row, end):
    return any(
        t < end and kind == "LabeledEvent" and "duplicate" in (label or "").lower()
        for t, kind, label in row["changes"]
    ) or any(
        max(t, e) < end and DUPLICATE_STATEMENT.search(text)
        for t, e, text in row["comments"]
    )


def pick(data, order_check=False):
    prior = load(ROOT / "configs/similar-reports.json")
    used = used_cases(data)
    base = data / "incident-judge"
    start, end = START, prior["dev_end"]
    if order_check:
        start, end = "2022-01-01T00:00:00Z", START
        for r in load(base / "collected.json")["rows"]:
            used.add(r["id"])
            if r["gold"]:
                used.add(r["id"].split("#")[0] + "#" + str(r["gold"]))
        base = base / "order-check"
    accepted = {}
    stats = {}
    for repo, h in prior["frozen_histories"].items():
        path = data / "m2/histories" / (repo.replace("/", "_") + ".jsonl")
        if checksum(path) != h:
            raise ValueError("Frozen history differs.")
        rows = {}
        for r in read_rows(path):
            n, when = r["number"], r["created"]
            if (
                not start <= when < end
                or (order_check and not marked_before(r, end))
                or r["body_since"] == when
                or f"{repo}#{n}" in used
            ):
                continue
            closes = [
                k
                for t, k, _ in r["changes"]
                if t < end and k in {"ClosedEvent", "ReopenedEvent"}
            ]
            if closes and closes[-1] == "ClosedEvent":
                rows[n] = r
        nums = sorted(rows)
        for i in range(0, len(nums), 100):
            ids = nums[i : i + 100]
            cache = (
                base / "events" / (sha256(canonical([repo, ids])).hexdigest() + ".json")
            )
            if not cache.exists():
                write_json(cache, opening_batch(repo, ids))
            candidates = {}
            for v in load(cache):
                n = v["number"]
                if n not in ids:
                    raise ValueError("Unexpected opening event.")
                row = rows[n]
                when = datetime.fromisoformat(
                    v["created_at"].replace(" ", "T") + "+00:00"
                )
                if (
                    v["title"] != row["titles"][0][1]
                    or not v["body"].strip()
                    or abs(
                        (when - datetime.fromisoformat(row["created"])).total_seconds()
                    )
                    > 90
                ):
                    continue
                candidates.setdefault(n, set()).add((v["title"], v["body"]))
            for n, forms in candidates.items():
                if len(forms) == 1:
                    title, body = next(iter(forms))
                    accepted[(repo, n)] = {
                        "title": title,
                        "body": body,
                        "when": rows[n]["created"],
                    }
        stats[repo] = {
            "eligible_edited": len(nums),
            "verified_openings": sum(r == repo for r, _ in accepted),
        }

    def select(repo, rows, api):
        owner, name = repo.split("/")
        ids = sorted(n for r, n in accepted if r == repo)
        if order_check:
            return {n: True for n in ids}
        marked = set()
        for i in range(0, len(ids), 75):
            batch = ids[i : i + 75]
            fields = " ".join(
                f"i{n}:issue(number:{n}){{number stateReason}}" for n in batch
            )
            found = api.graphql(
                "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
                + fields
                + "}}",
                owner=owner,
                name=name,
            )["repository"]
            for n in batch:
                native = found.get("i" + str(n)) or {}
                if native.get("stateReason") == "DUPLICATE" or marked_before(
                    rows[n], end
                ):
                    marked.add(n)
        controls = sorted(
            set(ids) - marked,
            key=lambda n: sha256(f"incident/fresh/{repo}#{n}".encode()).digest(),
        )[:75]
        stats[repo].update(signals=len(marked), controls_sampled=len(controls))
        return {n: n in marked for n in sorted(marked | set(controls))}

    collect(
        data / "m2",
        base,
        end=end,
        select=select,
        filename="collected.json",
        verified_openings=accepted,
    )
    all_rows = load(base / "collected.json")["rows"]
    parent = {}

    def root(k):
        parent.setdefault(k, k)
        while k != parent[k]:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for r in all_rows:
        if r["gold"]:
            parent[root(r["id"])] = root(r["id"].split("#")[0] + "#" + str(r["gold"]))
    forbidden = {root(k) for k in used}
    seen = set()
    final = []
    for r in sorted(
        all_rows,
        key=lambda v: (
            not bool(v["gold"]),
            sha256(("incident/family/" + v["id"]).encode()).digest(),
        ),
    ):
        group = root(r["id"])
        if group in forbidden or group in seen:
            continue
        seen.add(group)
        repo, n = r["id"].split("#")
        final.append({**r, "opening": accepted[(repo, int(n))]})
    final.sort(key=lambda r: r["id"])
    record = {
        "rows": final,
        "stats": stats,
        "sha256": sha256(canonical(final)).hexdigest(),
    }
    dest = base / "fresh.json"
    if dest.exists() and load(dest) != record:
        raise ValueError("Frozen fresh cohort differs.")
    write_json(dest, record)
    print(
        "New independent cohort",
        dict(Counter("positive" if r["gold"] else "negative" for r in final)),
        stats,
        flush=True,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--order-check", action="store_true")
    a = p.parse_args()
    pick(a.data, a.order_check)
