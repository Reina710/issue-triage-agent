"""Collect public repository, label, and issue-count metadata for M0."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEFAULT_REPOS = (
    "pytest-dev/pytest",
    "pydantic/pydantic",
    "python/mypy",
    "sphinx-doc/sphinx",
    "vitejs/vite",
    "vitest-dev/vitest",
    "vuejs/core",
)
API = "https://api.github.com"


class GitHub:
    def __init__(self):
        self.headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "issue-triage-agent-m0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.reset_at = {}

    def get(self, path, **params):
        resource = "search" if path.startswith("/search/") else "core"
        suffix = f"?{urlencode(params)}" if params else ""
        request = Request(f"{API}{path}{suffix}", headers=self.headers)
        for attempt in range(4):
            time.sleep(max(0, self.reset_at.get(resource, 0) - time.time()))
            try:
                with urlopen(request, timeout=20) as response:
                    if response.headers.get("X-RateLimit-Remaining") == "0":
                        self.reset_at[resource] = (
                            int(response.headers["X-RateLimit-Reset"]) + 1
                        )
                    return json.load(response), response.headers
            except HTTPError as error:
                if error.headers.get("X-RateLimit-Remaining") == "0":
                    self.reset_at[resource] = (
                        int(error.headers["X-RateLimit-Reset"]) + 1
                    )
                    continue
                retry_after = error.headers.get("Retry-After")
                if retry_after and error.code in (403, 429):
                    self.reset_at[resource] = time.time() + int(retry_after)
                    continue
                if error.code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise RuntimeError(f"GitHub API {error.code}: {path} ({params})") from error
                time.sleep(60 if error.code == 429 else 2**attempt)
            except (TimeoutError, URLError):
                if attempt == 3:
                    raise
                time.sleep(2**attempt)
        raise RuntimeError(f"GitHub rate limit did not reset: {resource}")

    def issue_count(self, query):
        for attempt in range(3):
            data, _ = self.get(
                "/search/issues", q=query, advanced_search="true", per_page=1
            )
            if not data["incomplete_results"]:
                return data["total_count"]
            time.sleep(2**attempt)
        raise RuntimeError(f"GitHub returned incomplete results: {query}")

    def labels(self, repo):
        names = []
        for page in range(1, 21):
            labels, headers = self.get(f"/repos/{repo}/labels", per_page=100, page=page)
            names.extend(label["name"] for label in labels)
            if 'rel="next"' not in headers.get("Link", ""):
                return sorted(names, key=str.casefold)
        raise RuntimeError(f"Label pagination limit reached: {repo}")


def is_duplicate_label(label):
    normalized = re.sub(r"[ /:_-]+", " ", label.casefold()).strip()
    return normalized in {
        "closed as duplicate", "closed duplicate", "duplicate", "duplicate issue",
        "duplicates", "kind duplicate", "resolution duplicate", "status duplicate",
        "type duplicate",
    }


def scout(github, repo):
    metadata, _ = github.get(f"/repos/{repo}")
    labels = github.labels(repo)
    duplicate_labels = [name for name in labels if is_duplicate_label(name)]
    duplicate_signals = ["status:duplicate"]
    duplicate_signals.extend(
        f"label:{json.dumps(name, ensure_ascii=False)}" for name in duplicate_labels
    )
    duplicate = " OR ".join(duplicate_signals)
    if len(duplicate_signals) > 1:
        duplicate = f"({duplicate})"
    issues = f"repo:{repo} is:issue"
    closed = f"{issues} is:closed"
    queries = {
        "closed": closed,
        "open": f"{issues} is:open",
        "labeled": f"{closed} has:label",
        "duplicate": f"{closed} {duplicate}",
        "linked_pr": f"{closed} linked:pr",
    }
    result = {
        "repo": repo,
        **{name: metadata[name] for name in (
            "html_url", "language", "stargazers_count", "pushed_at", "default_branch",
            "private", "archived", "has_issues",
        )},
        "duplicate_labels": duplicate_labels,
        "queries": queries,
        "counts": {name: github.issue_count(query) for name, query in queries.items()},
    }
    return result, labels


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    path.write_text(payload, encoding="utf-8", newline="\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", nargs="*", default=DEFAULT_REPOS)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--label-inventory", type=Path)
    args = parser.parse_args()
    for repo in args.repos:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
            parser.error(f"Invalid repository name: {repo}")

    github = GitHub()
    results, inventories = [], {}
    for repo in args.repos:
        result, inventories[repo] = scout(github, repo)
        results.append(result)
        print(f"{repo}: {result['counts']}", flush=True)
    write_json(args.output, {
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repos": results,
    })
    if args.label_inventory:
        write_json(args.label_inventory, inventories)


if __name__ == "__main__":
    main()
