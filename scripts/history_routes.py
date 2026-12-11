"""Rank earlier reports with time-scoped references, recent title retrieval and cross-attention."""

import math
import re
from bisect import bisect_left
from collections import defaultdict
from datetime import date

import numpy as np

from m1_gold import DUPLICATE_STATEMENT
from m2_search import check_time, redact
from similar_rank import order
from similar_reports import useful_body

# Consume the full reference so a bare number inside a different repository is never reused.
MENTION = re.compile(
    r"(?<![\w/.-])(?:https?://github\.com/(?P<url>[\w.-]+/[\w.-]+)/issues/|(?:(?P<slug>[\w.-]+/[\w.-]+))?#)"
    r"(?P<num>[1-9]\d{0,8})(?![\w/-])",
    re.I,
)


def mentioned(text, repo):
    return list(
        dict.fromkeys(
            int(m["num"])
            for m in MENTION.finditer(text)
            if (m["url"] or m["slug"] or repo).casefold() == repo.casefold()
        )
    )[:8]


def day(when):
    return date.fromisoformat(when[:10]).toordinal()


def passage(title, body):
    return redact(title[:400] + ". " + " ".join(useful_body(body).split())[:1100])


class EarlierLinks:
    def __init__(self, rows, repo):
        self.repo = repo
        self.rows = rows
        self.outgoing = defaultdict(list)
        self.incoming = defaultdict(list)
        self.starts = sorted((r["created"], i) for i, r in rows.items())
        for src, row in rows.items():
            first = {}
            for created, edited, text in row["comments"]:
                for match in DUPLICATE_STATEMENT.finditer(text):
                    owner = match[1] or match[2] or repo
                    dst = int(match[3])
                    if (
                        owner.casefold() != repo.casefold()
                        or dst not in rows
                        or rows[dst]["created"] >= row["created"]
                    ):
                        continue
                    known = max(created, edited, row["created"])
                    first[dst] = min(known, first.get(dst, known))
            for dst, known in first.items():
                self.outgoing[src].append((known, dst))
                self.incoming[dst].append(known)
        for values in self.incoming.values():
            values.sort()

    def prior_targets(self, n, when):
        return {dst for known, dst in self.outgoing.get(n, ()) if known < when}

    def recent(self, issues, initial, when, deadline):
        cutoff = date.fromordinal(day(when) - 365).isoformat()
        ns = [
            n
            for _, n in self.starts[
                bisect_left(self.starts, (cutoff, 0)) : bisect_left(
                    self.starts, (when, 0)
                )
            ]
        ]
        visible = [v for n in ns if (v := issues.view(n, when)) is not None]
        if not visible:
            return {}
        query = issues.encoder.vectors([redact(initial["title"][:500])], deadline)[0]
        dense = (
            issues.vectors[[issues.title_indices[v["title"]] for v in visible]] @ query
        )
        recency = np.array(
            [math.exp(-(day(when) - day(v["created_at"])) / 60) for v in visible]
        )
        top = np.argsort(-(dense + 0.08 * recency), kind="stable")[:12]
        return {visible[i]["issue"]: rank for rank, i in enumerate(top, 1)}


def extract(issues, graph, encoder, current, when, initial, found, baseline, deadline):
    check_time(deadline)
    old = order(found, "pairwise", baseline)
    base_rank = {r["issue"]: i for i, r in enumerate(old, 1)}
    rows = {r["issue"]: dict(r) for r in old}
    refs = set(mentioned(initial["title"] + "\n" + initial["body"], graph.repo))
    recent = graph.recent(issues, initial, when, deadline)
    routes = defaultdict(float)
    for n in set(base_rank) | set(recent):
        position = min(base_rank.get(n, 1000), recent.get(n, 1000))
        for target in graph.prior_targets(n, when):
            routes[target] += 1 / math.sqrt(position)
    priority = {}
    views = {}
    for n in sorted(set(rows) | refs | set(routes) | set(recent)):
        view = issues.view(n, when)
        if n == current or not view:
            continue
        views[n] = view
        if n not in rows:
            rows[n] = {k: view[k] for k in ("title", "issue", "ref", "created_at")}
            rows[n].update(
                title_rank=None, body_rank=None, read=False, features=[0] * 7
            )
        priority[n] = max(
            1 / math.sqrt(base_rank.get(n, 10000)),
            0.8 / math.sqrt(recent.get(n, 10000)),
            float(n in refs),
            min(1, routes[n]),
        )
    shortlist = sorted(views, key=lambda n: (-priority[n], base_rank.get(n, 10000), n))[
        :28
    ]
    documents = []
    for n in shortlist:
        history = graph.rows[n]
        body = history["body"] if history["body_since"] < when else ""
        documents.append(passage(views[n]["title"], body))
    scores = encoder.scores(
        passage(initial["title"], initial["body"]), documents, deadline
    )
    sem = dict(zip(shortlist, scores, strict=True))
    sem_order = {n: i for i, n in enumerate(sorted(sem, key=lambda v: (-sem[v], v)), 1)}
    result = []
    for n, v in views.items():
        r = rows[n]
        age = day(when) - day(v["created_at"])
        hist_refs = bisect_left(graph.incoming.get(n, []), when)
        signal = 1 / (1 + math.exp(-max(-40, min(40, sem.get(n, -20))) / 3))
        r["depth"] = [
            1 / math.sqrt(base_rank.get(n, 10000)),
            signal,
            1 / math.sqrt(sem_order.get(n, 10000)),
            1 / math.sqrt(recent.get(n, 10000)),
            min(1.0, routes[n]),
            float(n in refs),
            min(1.0, math.log1p(hist_refs) / 2),
            math.exp(-age / 35),
            math.exp(-age / 365),
            float(v["state"] == "open"),
            r["features"][0],
            r["features"][1],
            r["features"][5],
            r["features"][6],
        ]
        r["depth"] = [round(float(x), 7) for x in r["depth"]]
        r["history_link"] = bool(routes[n])
        r["mentioned"] = n in refs
        r["semantic_scored"] = n in sem
        result.append(r)
    check_time(deadline)
    return result


def score(row, weights):
    return sum(w * x for w, x in zip(weights, row["depth"], strict=True))


def ranked(rows, weights):
    return sorted(rows, key=lambda r: (-score(r, weights), r["issue"]))


def weights_for(cases):
    diffs = []
    for rows, target in cases:
        hit = next((r for r in rows if r["issue"] == target), None)
        if hit is None:
            continue
        hard = sorted(
            (r for r in rows if r is not hit),
            key=lambda r: -(r["depth"][0] + r["depth"][1] + r["depth"][3]),
        )[:12]
        for other in hard:
            diffs.append(np.subtract(hit["depth"], other["depth"]))
    if not diffs:
        raise ValueError("No earlier matched pairs for fitting.")
    x = np.stack(diffs)
    w = np.zeros(x.shape[1])
    for _ in range(35):
        miss = 1 / (1 + np.exp(np.clip(x @ w, -30, 30)))
        grad = 0.045 * w - x.T @ miss / len(x)
        hess = 0.045 * np.eye(len(w)) + (x.T * (miss * (1 - miss))) @ x / len(x)
        delta = np.linalg.solve(hess, grad)
        w -= delta
        if np.max(abs(delta)) < 1e-7:
            break
    return w.round(8).tolist()


def confidence(items, weights):
    if not items:
        return -100.0
    best = score(items[0], weights)
    next_score = score(items[1], weights) if len(items) > 1 else best
    return best + 0.65 * (best - next_score)
