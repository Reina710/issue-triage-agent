"""Search historical issue titles, bodies and identifiers without using future document frequencies."""

import math
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from urllib.parse import urlsplit

from m2_search import check_time, redact
from m4_baselines import search_query

STOP = set(
    [
        "a",
        "an",
        "the",
        "of",
        "at",
        "on",
        "it",
        "its",
        "we",
        "us",
        "in",
        "and",
        "or",
        "for",
        "from",
        "to",
        "this",
        "that",
        "with",
        "as",
        "is",
        "are",
        "be",
        "by",
        "been",
        "will",
        "can",
        "not",
        "when",
        "should",
        "would",
        "has",
        "had",
        "have",
        "do",
        "does",
        "how",
        "if",
        "then",
        "so",
        "than",
        "but",
        "my",
        "i",
        "am",
        "they",
        "there",
        "here",
        "which",
        "about",
        "after",
        "before",
        "why",
        "only",
        "you",
        "your",
        "using",
        "use",
        "used",
        "try",
        "like",
        "seems",
        "happens",
        "issue",
        "bug",
        "feature",
        "request",
        "expected",
        "actual",
        "behavior",
        "problem",
        "want",
        "repro",
        "reproduce",
        "running",
        "following",
        "version",
        "system",
        "additional",
        "information",
        "environment",
        "description",
        "steps",
        "example",
        "please",
        "thank",
        "thanks",
        "search",
        "searched",
        "github",
        "com",
        "https",
        "http",
        "www",
        "vite",
        "pydantic",
        "python",
        "node",
        "npm",
        "yarn",
        "pnpm",
        "checking",
        "checked",
        "latest",
        "help",
        "error",
        "fails",
        "issue",
        "template",
        "stackblitz",
        "codesandbox",
    ]
)
SKIP = re.compile(
    r"^(?:system info|system information|environment|versions?|before submitting|initial checks|validations?|checklist|additional context|pydantic version|python version)\b",
    re.IGNORECASE,
)
IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_$.-]{1,70}")
URL = re.compile(r"https?://[^\s<>()\[\]\"'\x60]+", re.IGNORECASE)
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
OPEN = "9999-12-31T23:59:59Z"


def useful_body(text):
    lines = re.sub(r"<!--.*?(?:-->|\Z)", " ", text[:6500], flags=re.DOTALL).splitlines()
    keep = []
    skip = False
    for line in lines:
        value = line.strip()
        heading = re.match(r"^#{1,6}\s+(.+)", value)
        if heading:
            skip = bool(SKIP.search(heading[1]))
        elif not skip and value and not re.match(r"^[-*]\s*\[[ xX]\]|^\x60{3}[\w+-]*$|^~~~", value):
            keep.append(value[:550])
    return "\n".join(keep)[:3600]


def reproduction_keys(text):
    keys = set()
    for url in URL.findall(text):
        try:
            parts = urlsplit(url)
            if parts.username or parts.password or parts.port is not None:
                continue
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        path = parts.path.rstrip("/.,;")
        if host in {"stackblitz.com", "www.stackblitz.com"}:
            match = re.fullmatch(r"/(?:edit|fork)/([a-zA-Z0-9_-]{5,100})(?:/.*)?", path)
        elif host in {"codesandbox.io", "www.codesandbox.io"}:
            match = re.fullmatch(r"/(?:s|p/sandbox|p/devbox)/([a-zA-Z0-9_-]{5,100})(?:/.*)?", path)
        else:
            continue
        if match:
            keys.add("repro/" + host.removeprefix("www.") + "/" + match[1].casefold())
    return keys


def terms_for(text, token_limit):
    text = redact(text)
    result = Counter(sorted(reproduction_keys(text)))
    prev = None
    for token in IDENT.findall(URL.sub(" ", text))[:token_limit]:
        token = token.strip("._-")
        bits = [p.casefold() for p in re.split(r"[^A-Za-z0-9]+", CAMEL.sub(" ", token)) if p]
        if len(bits) > 1 and 3 <= len(token) <= 64 and re.search(r"[_.$]|[a-z][A-Z]", token):
            result["symbol/" + token.casefold()] += 1
        for word in bits:
            if len(word) < 2 or word in STOP or word.isdecimal():
                prev = None
                continue
            result[word] += 1
            if prev:
                result[prev + " " + word] += 1
            prev = word
    return result


class ReportIndex:
    """Filter each document version before counting document frequencies or ranking matches."""

    def __init__(self, rows, deadline=float("inf")):
        self.rows = rows
        self.starts = sorted(r["created"] for r in rows.values())
        self.entries = []
        self.postings = defaultdict(list)
        for i, (n, row) in enumerate(rows.items()):
            if i % 40 == 0:
                check_time(deadline)
            titles = row["titles"]
            for j, (started, title) in enumerate(titles):
                until = titles[j + 1][0] if j + 1 < len(titles) else OPEN
                self.add(n, started, until, terms_for(title[:500], 55), title=True)
            self.add(
                n,
                max(row["created"], row["body_since"]),
                OPEN,
                terms_for(useful_body(row["body"]), 230),
                title=False,
            )
        check_time(deadline)

    def add(self, number, start, until, tokens, *, title):
        index = len(self.entries)
        scale = (3.0 if title else 1.0) / (0.82 + 0.18 * min(len(tokens) / (15 if title else 120), 4))
        self.entries.append((number, start, until))
        for term, freq in tokens.items():
            self.postings[term].append((index, (2 * freq / (1 + freq)) * scale))

    def body_search(self, initial, current, when, deadline):
        title = terms_for(initial["title"][:500], 55)
        body = terms_for(useful_body(initial["body"][:3600]), 185)
        n_docs = bisect_left(self.starts, when)
        scores = defaultdict(float)
        weights = {}
        for term in dict.fromkeys([*title, *body]):
            check_time(deadline)
            hits = {}
            for index, weight in self.postings.get(term, ()):
                n, start, until = self.entries[index]
                if n != current and start < when <= until and weight > hits.get(n, 0):
                    hits[n] = weight
            if not hits:
                continue
            idf = math.log1p((n_docs - len(hits) + 0.5) / (len(hits) + 0.5))
            if idf < 0.75:
                continue
            kind = 2.0 if term.startswith("symbol/") else 0.65 if " " in term else 1.0
            if term.startswith("repro/"):
                kind = 6.0 if len(hits) <= 2 else 0.4
            weights[term] = idf * kind
            qweight = weights[term] * (3 if term in title else 1)
            for n, strength in hits.items():
                scores[n] += qweight * strength
        return sorted(scores, key=lambda n: (-scores[n], n))[:25], weights


def overlap(a, b, weights):
    if not a or not b:
        return 0.0
    common = sum(weights.get(t, 0.0) for t in sorted(a.keys() & b.keys()))
    left = sum(weights.get(t, 1.0) for t in a)
    right = sum(weights.get(t, 1.0) for t in b)
    return min(1.0, common / math.sqrt(max(left * right, 1)))


def vote(rank):
    return 1 / (3 + rank) if rank else 0


def rank_reports(index, issue_index, repo, current, when, initial, actions, deadline):
    check_time(deadline)
    query = search_query(initial["title"][:500], initial["body"][:3600])
    title_hits = issue_index.search(query, when, 10, None, deadline)
    lexical, weights = index.body_search(initial, current, when, deadline)
    title_ranks = {r["issue"]: rank for rank, r in enumerate(title_hits, 1)}
    title_scores = {r["issue"]: r["ranks"].get("cosine", 0) for r in title_hits}
    seen, read = {}, set()
    for kind, data in actions:
        if kind not in ("read_issue", "search_issues"):
            continue
        for rank, row in enumerate(data.get("hits", [data]), 1):
            n = row.get("issue")
            if (
                type(n) is not int
                or row.get("ref") != f"issue#{n}"
                or row.get("created_at", OPEN) >= when
                or n == current
            ):
                continue
            if kind == "read_issue":
                read.add(n)
            else:
                seen[n] = min(rank, seen.get(n, rank))
    body_ranks = {n: i for i, n in enumerate(lexical, 1)}
    current_title = terms_for(initial["title"][:500], 55)
    current_body = terms_for(useful_body(initial["body"][:3600]), 185)
    candidates = []
    for n in sorted(set(title_ranks) | set(lexical) | set(seen) | read):
        if n == current:
            continue
        visible = issue_index.view(n, when)
        if not visible:
            continue
        history = index.rows[n]
        old_title = terms_for(visible["title"][:500], 55)
        old_body = (
            terms_for(useful_body(history["body"]), 230) if history["body_since"] < when else Counter()
        )
        title_match = overlap(current_title, old_title, weights)
        body_match = overlap(current_body, old_body, weights)
        shared = (current_title.keys() | current_body.keys()) & (old_title.keys() | old_body.keys())
        same_repro = any(t.startswith("repro/") and weights.get(t, 0) > 8 for t in shared)
        title_rank, body_rank, agent_rank = title_ranks.get(n), body_ranks.get(n), seen.get(n)
        fusion = vote(title_rank) + vote(body_rank) + 0.32 * vote(agent_rank) + 0.025 * (n in read)
        fusion += 0.12 * title_match + 0.07 * body_match + 0.3 * same_repro
        candidates.append(
            {
                "issue": n,
                "title": visible["title"][:220],
                "ref": visible["ref"],
                "created_at": visible["created_at"],
                "title_rank": title_rank,
                "body_rank": body_rank,
                "agent_rank": agent_rank,
                "read": n in read,
                "fusion": round(fusion, 8),
                "features": [
                    title_match,
                    body_match,
                    max(0, title_scores.get(n, 0)),
                    4 * vote(title_rank),
                    4 * vote(body_rank),
                    float(same_repro),
                    float(any(t.startswith("symbol/") and weights.get(t, 0) > 7 for t in shared)),
                ],
            }
        )
    check_time(deadline)
    return sorted(candidates, key=lambda x: (-x["fusion"], x["issue"]))


def confidence(ranked):
    if not ranked:
        return 0.0
    first = ranked[0]
    title, body, cosine, title_rank, body_rank, repro, symbol = first["features"]
    margin = max(0.0, min(1.0, (first["fusion"] - ranked[1]["fusion"]) / 0.25)) if len(ranked) > 1 else 1.0
    return round(
        0.22 * title
        + 0.24 * body
        + 0.18 * cosine
        + 0.12 * min(title_rank, body_rank)
        + 0.12 * margin
        + 0.07 * symbol
        + 0.22 * repro,
        7,
    )
