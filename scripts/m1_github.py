"""Cached GitHub reads for the M1 historical dataset."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


API = "https://api.github.com"
PR_FIELDS = "number mergedAt repository { nameWithOwner }"
TARGET_FIELDS = "... on Issue { number createdAt repository { nameWithOwner } }"
TIMELINE_TYPES = (
    "CLOSED_EVENT, REOPENED_EVENT, LABELED_EVENT, UNLABELED_EVENT, "
    "MARKED_AS_DUPLICATE_EVENT, UNMARKED_AS_DUPLICATE_EVENT, "
    "CROSS_REFERENCED_EVENT, RENAMED_TITLE_EVENT"
)
TIMELINE = f"""
    pageInfo {{ endCursor hasNextPage }}
    nodes {{
        __typename
        ... on ClosedEvent {{
            id createdAt stateReason duplicateOf {{ {TARGET_FIELDS} }}
            closer {{ ... on PullRequest {{ {PR_FIELDS} }} }}
        }}
        ... on ReopenedEvent {{ id createdAt }}
        ... on LabeledEvent {{ id createdAt label {{ name }} }}
        ... on UnlabeledEvent {{ id createdAt label {{ name }} }}
        ... on MarkedAsDuplicateEvent {{
            id createdAt canonical {{ {TARGET_FIELDS} }} duplicate {{ {TARGET_FIELDS} }}
        }}
        ... on UnmarkedAsDuplicateEvent {{ id createdAt duplicate {{ {TARGET_FIELDS} }} }}
        ... on CrossReferencedEvent {{
            id createdAt willCloseTarget source {{ ... on PullRequest {{ {PR_FIELDS} }} }}
        }}
        ... on RenamedTitleEvent {{ id createdAt previousTitle }}
    }}
"""
COMMENTS = """
    pageInfo { endCursor hasNextPage }
    nodes { id createdAt lastEditedAt authorAssociation body }
"""
ISSUES = f"""
query($owner: String!, $name: String!, $after: String, $since: DateTime!) {{
  repository(owner: $owner, name: $name) {{
    issues(first: 30, after: $after, states: CLOSED, filterBy: {{since: $since}},
           orderBy: {{field: CREATED_AT, direction: DESC}}) {{
      pageInfo {{ endCursor hasNextPage }}
      nodes {{
        id number createdAt closedAt lastEditedAt stateReason
        timelineItems(first: 25, itemTypes: [{TIMELINE_TYPES}]) {{ {TIMELINE} }}
        comments(first: 10) {{ {COMMENTS} }}
      }}
    }}
  }}
}}
"""
ISSUE_TEXTS = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Issue { id title body lastEditedAt }
  }
}
"""
BRANCH_TIP = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { oid } }
  }
}
"""
COMMITS = """
query($owner: String!, $name: String!, $oid: GitObjectID!, $from: GitTimestamp!, $to: GitTimestamp!,
      $after: String) {
  repository(owner: $owner, name: $name) {
    object(oid: $oid) {
      ... on Commit {
        history(first: 100, since: $from, until: $to, after: $after) {
          pageInfo { endCursor hasNextPage }
          nodes { oid committedDate authoredDate }
        }
      }
    }
  }
}
"""


class GitHub:
    def __init__(self, cache, open_request=None):
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            raise RuntimeError("Set GH_TOKEN or GITHUB_TOKEN in the environment.")
        self.cache = cache
        self.open_request=open_request
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "issue-triage-agent-m1",
            "Content-Type": "application/json",
        }
        self.reset_at = {}

    def request(self, url, body=None):
        payload = json.dumps(body, sort_keys=True).encode() if body else None
        digest = sha256(url.encode() + b"\0" + (payload or b"")).hexdigest()
        cache_path = self.cache / f"{digest}.json"
        if cache_path.exists():
            return json.loads(cache_path.read_text(encoding="utf-8"))
        request = Request(url, data=payload, headers=self.headers)
        resource = "graphql" if body else "core"
        for attempt in range(5):
            time.sleep(max(0, self.reset_at.get(resource, 0) - time.time()))
            try:
                with (self.open_request or urlopen)(request, timeout=40) as response:
                    headers = response.headers
                    value = json.load(response)
            except HTTPError as error:
                if error.headers.get("X-RateLimit-Remaining") == "0":
                    self.reset_at[resource] = int(error.headers["X-RateLimit-Reset"]) + 1
                    continue
                if error.code == 429 or error.headers.get("Retry-After"):
                    self.reset_at[resource] = time.time() + int(error.headers.get("Retry-After", 60))
                    continue
                if error.code < 500 or attempt == 4:
                    raise
                time.sleep(2**attempt)
                continue
            except (TimeoutError, URLError):
                if attempt == 4:
                    raise
                time.sleep(2**attempt)
                continue

            if headers.get("X-RateLimit-Remaining") == "0":
                self.reset_at[resource] = int(headers["X-RateLimit-Reset"]) + 1
            if payload and value.get("errors"):
                if any(error.get("type") == "RATE_LIMITED" for error in value["errors"]):
                    self.reset_at[resource] = int(headers["X-RateLimit-Reset"]) + 1
                    continue
                raise RuntimeError("; ".join(error["message"] for error in value["errors"]))
            link = headers.get("Link", "")
            result = {"value": value, "has_next": 'rel="next"' in link}
            next_link = re.search(r'<([^>]+)>;\s*rel="next"', link)
            if next_link:
                result["next"] = next_link[1]
            write_json(cache_path, result)
            return result
        raise RuntimeError(f"GitHub request exhausted retries: {resource}")

    def graphql(self, query, **variables):
        return self.request(f"{API}/graphql", {"query": query, "variables": variables})["value"]["data"]

    def issue_pages(self, repo, begin, end):
        owner, name = repo.split("/")
        after = None
        while True:
            data = self.graphql(ISSUES, owner=owner, name=name, after=after, since=begin)
            page = data["repository"]["issues"]
            yield [
                item for item in page["nodes"]
                if begin <= item["createdAt"] < end and item["closedAt"] < end
            ]
            if not page["pageInfo"]["hasNextPage"] or page["nodes"][-1]["createdAt"] < begin:
                return
            after = page["pageInfo"]["endCursor"]

    def complete(self, issue, field):
        page = issue[field]
        yield from page["nodes"]
        while page["pageInfo"]["hasNextPage"]:
            if field == "comments":
                selection = f"comments(first: 50, after: $after) {{ {COMMENTS} }}"
            else:
                selection = f"""
                timelineItems(first: 100, after: $after, itemTypes: [{TIMELINE_TYPES}]) {{
                    {TIMELINE}
                }}
                """
            query = f"query($id: ID!, $after: String) {{ node(id: $id) {{ ... on Issue {{ {selection} }} }} }}"
            data = self.graphql(query, id=issue["id"], after=page["pageInfo"]["endCursor"])
            page = data["node"][field]
            yield from page["nodes"]

    def pr_files(self, repo, number):
        for page in range(1, 31):
            url = f"{API}/repos/{repo}/pulls/{number}/files?{urlencode({'per_page': 100, 'page': page})}"
            result = self.request(url)
            yield from result["value"]
            if not result["has_next"]:
                return
        raise RuntimeError(f"GitHub file list truncated for {repo}#{number}")

    def issue_metadata(self, repo, numbers):
        if not numbers:
            return {}
        owner, name = repo.split("/")
        aliases = "\n".join(f"""
            i{number}: issue(number: {number}) {{
                createdAt repository {{ nameWithOwner }}
            }}
            """ for number in sorted(numbers))
        data = self.graphql(
            f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {aliases} }} }}",
            owner=owner, name=name,
        )
        return {int(key[1:]): value for key, value in data["repository"].items()}

    def commit_history(self, repo, begin, end):
        owner, name = repo.split("/")
        branch = self.graphql(BRANCH_TIP, owner=owner, name=name)["repository"]["defaultBranchRef"]
        tip = branch["target"]["oid"]
        after = None
        rows = []
        while True:
            data = self.graphql(
                COMMITS, owner=owner, name=name, oid=tip, **{"from": begin, "to": end}, after=after,
            )
            page = data["repository"]["object"]["history"]
            rows.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                return {"branch": branch["name"], "observed_tip": tip, "commits": rows}
            after = page["pageInfo"]["endCursor"]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
    ) as handle:
        handle.write(text)
        scratch = Path(handle.name)
    try:
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)
