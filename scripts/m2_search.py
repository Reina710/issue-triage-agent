"""Historical issue views and BM25/dense reciprocal-rank fusion."""

import math
import re
from collections import Counter
from functools import lru_cache
from time import monotonic

import numpy as np


def check_time(deadline):
    if monotonic() >= deadline:
        raise TimeoutError("Tool deadline reached.")


def redact(text):
    text = re.sub(
        r"(?i)\b(?:sk-(?:ws-)?[\w.-]{20,}|gh[pousr]_[\w]{24,}|github_pat_[\w]{24,})", "[credential]", text
    )
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "[email]", text)
    return re.sub(r"(?<![\w/])@[\w-]+", "[user]", text)


@lru_cache(maxsize=32_000)
def terms(text):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return Counter(re.findall(r"[^\W_]+", text.casefold()))


def hybrid(query, keys, lexical, vectors, query_vector, limit, deadline):
    if not keys:
        return []
    wanted = tuple(terms(query))
    n = len(keys)
    sizes = np.asarray([counts.total() for counts in lexical], dtype=np.float64)
    adjustment = 1.2 * (0.25 + 0.75 * sizes / max(1.0, sizes.mean()))
    bm = np.zeros(n)
    for term in wanted:
        check_time(deadline)
        counts = np.fromiter((doc.get(term, 0) for doc in lexical), dtype=np.float64, count=n)
        frequency = np.count_nonzero(counts)
        bm += math.log1p((n - frequency + 0.5) / (frequency + 0.5)) * 2.2 * counts / (counts + adjustment)
    similarity = vectors @ query_vector
    lexical_order = [int(i) for i in np.argsort(-bm, kind="stable") if bm[i] > 0]
    dense_order = np.argsort(-similarity, kind="stable").tolist()
    lexical_ranks = {i: rank for rank, i in enumerate(lexical_order, 1)}
    dense_ranks = {i: rank for rank, i in enumerate(dense_order, 1)}
    fused = [
        (1 / (60 + dense_ranks[i]) + (1 / (60 + lexical_ranks[i]) if i in lexical_ranks else 0), i)
        for i in range(n)
    ]
    check_time(deadline)
    return [
        (
            keys[i],
            {
                "rrf": round(score, 6),
                "bm25_rank": lexical_ranks.get(i),
                "dense_rank": dense_ranks[i],
                "bm25": round(float(bm[i]), 5),
                "cosine": round(float(similarity[i]), 5),
            },
        )
        for score, i in sorted(fused, key=lambda pair: (-pair[0], keys[pair[1]]))[:limit]
    ]


class IssueIndex:
    def __init__(self, rows, encoder):
        self.rows = {row["number"]: row for row in sorted(rows, key=lambda r: r["number"])}
        self.encoder = encoder
        titles = sorted({redact(title) for row in self.rows.values() for _, title in row["titles"]})
        self.title_indices = {title: i for i, title in enumerate(titles)}
        self.vectors = encoder.vectors(titles) if titles else None

    def view(self, number, as_of):
        row = self.rows.get(number)
        if not row or row["created"] >= as_of:
            return None
        title = next((title for when, title in reversed(row["titles"]) if when < as_of), None)
        if title is None:
            return None
        labels = set()
        state = "open"
        for when, kind, label in row["changes"]:
            if when >= as_of:
                continue
            if kind == "ClosedEvent":
                state = "closed"
            elif kind == "ReopenedEvent":
                state = "open"
            elif kind == "LabeledEvent" and label:
                labels.add(label)
            elif kind == "UnlabeledEvent":
                labels.discard(label)
        return {
            "issue": number,
            "ref": f"issue#{number}",
            "title": redact(title),
            "state": state,
            "labels": sorted(labels),
            "created_at": row["created"],
        }

    def read(self, number, as_of, limit):
        result = self.view(number, as_of)
        if result is None:
            raise LookupError("No visible issue with that number at this time.")
        row = self.rows[number]
        body = redact(row["body"][:3000]) if row["body_since"] < as_of else None
        comments = [
            {"created_at": created, "text": redact(text[:450])}
            for created, available, text in row["comments"]
            if created < as_of and available < as_of
        ]
        return {
            **result,
            "body": body,
            "body_truncated": body is not None and len(row["body"]) > 3000,
            "comments": comments[:limit],
        }

    def search(self, query, as_of, limit, label, deadline):
        visible = {}
        for idx, number in enumerate(self.rows):
            if idx % 256 == 0:
                check_time(deadline)
            item = self.view(number, as_of)
            if item and (not label or label in item["labels"]):
                visible[number] = item
        if not visible:
            return []
        titles = [item["title"] for item in visible.values()]
        vectors = self.vectors[[self.title_indices[title] for title in titles]]
        query_vector = self.encoder.vectors([query], deadline)[0]
        ranked = hybrid(
            query, list(visible), [terms(title) for title in titles], vectors, query_vector, limit, deadline
        )
        output = []
        for number, ranks in ranked:
            row = self.rows[number]
            summary = redact(" ".join(row["body"][:550].split())[:220]) if row["body_since"] < as_of else None
            output.append({**visible[number], "summary": summary, "ranks": ranks})
        return output
