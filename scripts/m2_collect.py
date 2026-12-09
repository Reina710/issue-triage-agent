"""Build private, gold-independent histories for the main repositories."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from m1_github import API, GitHub, write_json

ROOT = Path(__file__).resolve().parents[1]
IDS = """
query($owner:String!, $repo:String!, $after:String) {
 repository(owner:$owner, name:$repo) {
  issues(first:100, after:$after, orderBy:{field:CREATED_AT,direction:ASC}) {
   pageInfo {hasNextPage endCursor} nodes {id createdAt}
  }
 }
}"""
KINDS = "RENAMED_TITLE_EVENT, LABELED_EVENT, UNLABELED_EVENT, CLOSED_EVENT, REOPENED_EVENT"
FIELDS = """
 __typename
 ... on RenamedTitleEvent {createdAt previousTitle currentTitle}
 ... on LabeledEvent {createdAt label {name}}
 ... on UnlabeledEvent {createdAt label {name}}
 ... on ClosedEvent {createdAt}
 ... on ReopenedEvent {createdAt}
"""
ITEMS = (
    f"timelineItems(first:30,itemTypes:[{KINDS}]) {{ pageInfo {{hasNextPage endCursor}} nodes {{{FIELDS}}} }}"
)
DETAILS = f"""
query($ids:[ID!]!) {{ nodes(ids:$ids) {{ ... on Issue {{
 id number createdAt title body lastEditedAt
 comments(first:8) {{pageInfo {{hasNextPage}} nodes {{createdAt lastEditedAt body}}}}
 {ITEMS}
}} }} }}"""
MORE = f"""
query($id:ID!, $after:String!) {{ node(id:$id) {{... on Issue {{
 timelineItems(first:100,after:$after,itemTypes:[{KINDS}]) {{
  pageInfo {{hasNextPage endCursor}} nodes {{{FIELDS}}}
 }}
}} }} }}"""


def branch_activity(github, repo, branch, begin):
    params = urlencode({"ref": f"refs/heads/{branch}", "direction": "desc", "per_page": 100})
    base = f"{API}/repos/{repo}/activity"
    url = f"{base}?{params}"
    rows = []
    while url:
        if urlsplit(url)[:2] != urlsplit(base)[:2]:
            raise ValueError("Unexpected GitHub activity pagination origin.")
        page = github.request(url)
        for event in page["value"]:
            if event["ref"] == f"refs/heads/{branch}":
                rows.append({k: event[k] for k in ("id", "timestamp", "activity_type", "before", "after")})
        if rows and rows[-1]["timestamp"] < begin:
            break
        url = page.get("next")
        if page["has_next"] and not url:
            raise ValueError("Missing GitHub activity pagination cursor.")
    return sorted(rows, key=lambda e: (e["timestamp"], e["id"]))


def history(github, node):
    page = node["timelineItems"]
    events = list(page["nodes"])
    while page["pageInfo"]["hasNextPage"]:
        page = github.graphql(MORE, id=node["id"], after=page["pageInfo"]["endCursor"])["node"]["timelineItems"]
        events.extend(page["nodes"])
    events = [event for event in events if event]
    renames = [event for event in events if event["__typename"] == "RenamedTitleEvent"]
    title = renames[0]["previousTitle"] if renames else node["title"]
    titles = [[node["createdAt"], title]] + [[e["createdAt"], e["currentTitle"]] for e in renames]
    changes = []
    for event in events:
        kind = event["__typename"]
        if kind in {"LabeledEvent", "UnlabeledEvent", "ClosedEvent", "ReopenedEvent"}:
            changes.append([event["createdAt"], kind, (event.get("label") or {}).get("name")])
    return {
        "number": node["number"],
        "created": node["createdAt"],
        "titles": titles,
        "body_since": node["lastEditedAt"] or node["createdAt"],
        "body": node["body"] or "",
        "changes": changes,
        "comments": [
            [c["createdAt"], c["lastEditedAt"] or c["createdAt"], c["body"]]
            for c in node["comments"]["nodes"]
            if c
        ],
        "more_comments": node["comments"]["pageInfo"]["hasNextPage"],
    }


def build(github, repo, cutoff, folder):
    owner, name = repo.split("/")
    cursor = None
    ids = []
    while True:
        page = github.graphql(IDS, owner=owner, repo=name, after=cursor)["repository"]["issues"]
        ids.extend(item["id"] for item in page["nodes"] if item["createdAt"] < cutoff)
        if not page["pageInfo"]["hasNextPage"] or page["nodes"][-1]["createdAt"] >= cutoff:
            break
        cursor = page["pageInfo"]["endCursor"]
    if len(ids) != len(set(ids)):
        raise ValueError("GitHub repeated an issue ID during pagination.")
    print(f"{repo}: {len(ids)} historical issue IDs", flush=True)
    destination = folder / "histories" / f"{repo.replace('/', '_')}.jsonl"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".partial")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        for start in range(0, len(ids), 40):
            batch = ids[start : start + 40]
            nodes = github.graphql(DETAILS, ids=batch)["nodes"]
            for expected, node in zip(batch, nodes, strict=True):
                if not node or node["id"] != expected or node["createdAt"] >= cutoff:
                    raise ValueError("An historical issue changed identity.")
                stream.write(
                    json.dumps(history(github, node), ensure_ascii=False, separators=(",", ":")) + "\n"
                )
            if start % 1000 == 0:
                print(f"{repo}: {min(start + 40, len(ids))}/{len(ids)}", flush=True)
    temporary.replace(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--m1-dir", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()
    config = json.loads((ROOT / "configs/experiment.json").read_text(encoding="utf-8"))
    if args.repo not in config["repositories"]["main"]:
        parser.error("Dev collection is limited to the two configured main repositories.")
    folder = args.data_dir.resolve()
    if folder.is_relative_to(ROOT) and not folder.is_relative_to(ROOT / ".local"):
        parser.error("Keep historical issue text in a private data directory.")
    github = GitHub(folder / "github")
    slug = args.repo.replace("/", "_")
    commit_index = json.loads((args.m1_dir / "commits" / f"{slug}.json").read_text(encoding="utf-8"))
    events = branch_activity(github, args.repo, commit_index["branch"], config["data"]["dev_from"])
    write_json(folder / "activity" / f"{slug}.json", {"branch": commit_index["branch"], "events": events})
    print(f"{args.repo}: {len(events)} branch events", flush=True)
    build(github, args.repo, config["data"]["heldout_from"], folder)


if __name__ == "__main__":
    main()
