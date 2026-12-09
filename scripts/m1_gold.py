"""Derive labels, duplicates and file gold from GitHub evidence."""

from datetime import datetime
from pathlib import PurePosixPath
import re


TOPICS = {"bug", "feature", "question", "docs"}
MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
DUPLICATE_STATEMENT = re.compile(
    r"(?im)^\s*(?:this (?:is (?:a )?)?)?duplicate of\s+"
    r"(?:(?:https://github\.com/([\w.-]+/[\w.-]+)/issues/)|(?:([\w.-]+/[\w.-]+)?#))"
    r"([1-9][0-9]*)\b"
)
SOURCE_SUFFIXES = {
    ".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue",
}
TEST_DIRS = {
    "test", "tests", "testing", "test-data", "testdata", "__tests__", "fixtures",
    "__fixtures__", "__snapshots__", "playground",
}


def classify(change_events, mapping, duplicate):
    active = {}
    for event in change_events:
        name = event["label"]["name"]
        if event["__typename"] == "LabeledEvent":
            active[name] = event
        else:
            active.pop(name, None)
    matches = {
        category: [active[name]["id"] for name in names if name in active]
        for category, names in mapping.items()
    }
    topics = sorted(category for category in TOPICS if matches[category])
    topic = topics[0] if len(topics) == 1 else None
    if duplicate or matches["duplicate"]:
        label = "duplicate"
    elif matches["invalid_or_wontfix"]:
        label = "invalid_or_wontfix"
    else:
        label = topic
    return label, topic, [event for category in matches.values() for event in category]


def on_issue(target, record):
    return bool(
        target and target.get("number") == record["number"]
        and target["repository"]["nameWithOwner"].casefold() == record["repo"].casefold()
    )


def older_local_issue(target, record):
    return bool(
        target and target.get("createdAt", record["created_at"]) < record["created_at"]
        and target["repository"]["nameWithOwner"].casefold() == record["repo"].casefold()
    )


def comment_candidates(comments, repo, freeze):
    proposals = {}
    for comment in comments:
        if comment["authorAssociation"] not in MAINTAINER or comment["createdAt"] >= freeze:
            continue
        if comment["lastEditedAt"] and comment["lastEditedAt"] >= freeze:
            continue
        for match in DUPLICATE_STATEMENT.finditer(comment["body"]):
            owner = match[1] or match[2] or repo
            if owner.casefold() == repo.casefold():
                proposals[int(match[3])] = comment["id"]
    return proposals


def is_source(path):
    source = PurePosixPath(path)
    name = source.name.casefold()
    directories = set(map(str.casefold, source.parts[:-1]))
    return (
        source.suffix.casefold() in SOURCE_SUFFIXES
        and not directories & TEST_DIRS
        and not name.startswith("test_")
        and not re.search(r"(?:_test|[.-](?:test|spec))\.[^.]+$", name)
    )


def merged_repairs(events, record, freeze):
    links = {}
    for event in events:
        if event["__typename"] == "ClosedEvent":
            pr = event["closer"]
        elif event["__typename"] == "CrossReferencedEvent" and event["willCloseTarget"]:
            pr = event["source"]
        else:
            continue
        if pr and (merged := pr.get("mergedAt")) and record["created_at"] <= merged < freeze:
            pr_repo = pr["repository"]["nameWithOwner"]
            if pr_repo.casefold() == record["repo"].casefold():
                links[pr["number"]] = event["id"]
    return links


def derive(issue, repo, events, comments, mapping, freeze, github):
    record = {
        "repo": repo,
        "number": issue["number"],
        "node_id": issue["id"],
        "created_at": issue["createdAt"],
        "closed_at": issue["closedAt"],
        "unchanged_body": not issue["lastEditedAt"],
    }
    record["initial_title"] = next(
        (event["previousTitle"] for event in events if event and event["__typename"] == "RenamedTitleEvent"),
        None,
    )
    events = [event for event in events if event and event["createdAt"] < freeze]
    transitions = [
        (i, event) for i, event in enumerate(events)
        if event["__typename"] in {"ClosedEvent", "ReopenedEvent"}
    ]
    if not transitions or transitions[-1][1]["__typename"] != "ClosedEvent":
        return {**record, "missing_closure": True}
    close_index, close = transitions[-1]
    closed_at = datetime.fromisoformat(issue["closedAt"])
    event_at = datetime.fromisoformat(close["createdAt"])
    if abs((event_at - closed_at).total_seconds()) > 2:
        return {**record, "missing_closure": True}
    native = close["duplicateOf"]
    native_evidence = close["id"] if native else None
    unmarked = False
    for event in events:
        if event["__typename"] == "MarkedAsDuplicateEvent" and on_issue(event["duplicate"], record):
            native = event["canonical"]
            native_evidence = event["id"]
            unmarked = False
        elif event["__typename"] == "UnmarkedAsDuplicateEvent" and on_issue(event["duplicate"], record):
            native = native_evidence = None
            unmarked = True

    duplicate_signal = bool(native) or (close["stateReason"] == "DUPLICATE" and not unmarked)
    duplicate_gold = native["number"] if older_local_issue(native, record) else None
    duplicate_evidence = native_evidence if duplicate_gold else None
    proposals = comment_candidates(comments, repo, freeze)
    if not duplicate_gold and not native and not unmarked and proposals:
        targets = github.issue_metadata(repo, proposals)
        candidates = [n for n, target in targets.items() if older_local_issue(target, record)]
        if len(candidates) == 1:
            duplicate_gold = candidates[0]
            duplicate_evidence = proposals[duplicate_gold]
        duplicate_signal = True

    label_gold, topic, label_evidence = classify(
        (event for event in events[:close_index + 1]
         if event["__typename"] in {"LabeledEvent", "UnlabeledEvent"}),
        mapping,
        duplicate_signal,
    )
    repairs = merged_repairs(events, record, freeze)
    files = {}
    for number, evidence in repairs.items():
        for file in github.pr_files(repo, number):
            name = file["filename"]
            if is_source(name):
                files.setdefault(name, []).append({"pr": number, "event": evidence})

    return {
        **record,
        "label_gold": label_gold,
        "topic_at_close": topic,
        "label_evidence": {
            "closed": close["id"], "labels": label_evidence, "duplicate": duplicate_evidence,
        },
        "duplicate_gold": duplicate_gold,
        "duplicate_evidence": duplicate_evidence,
        "duplicate_ambiguous": duplicate_gold is None and label_gold == "duplicate",
        "files_gold": sorted(files) if repairs else None,
        "file_evidence": files,
        "repair_prs": sorted(repairs),
    }
