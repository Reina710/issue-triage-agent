"""Retrieve source paths from the verified tree and from earlier first-parent changes."""

import io
import math
import re
from collections import Counter, OrderedDict, defaultdict
from pathlib import PurePosixPath

from m1_gold import is_source
from m2_search import check_time
from similar_reports import STOP, useful_body

WORDS = re.compile(r"[A-Za-z][A-Za-z_0-9$]{1,75}")
SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[_$]+")
DEFINITION = re.compile(
    r"\b(?:class|def|function|enum|interface|type|const|(?:async\s+)?function\*)\s+([A-Za-z_$][\w$]*)"
)
COMMON = STOP | set(
    "true false none null self cls return function class const def import export async await let var str int dict list object string type any src packages lib internal fix fixes fixed update add added changes change feat refactor test tests chore ci release bump typing does not new get set error description reprod reproduction".split()
)


def keywords(text):
    tokens = []
    for token in WORDS.findall(text):
        parts = [p.lower() for p in SPLIT.split(token) if p]
        if len(parts) > 1 and 3 <= len(token) <= 65:
            tokens.append("=" + token.lower())
        tokens.extend(
            p for p in parts if p not in COMMON and len(p) > 1 and not p.isdecimal()
        )
    return tokens


def query_fields(initial):
    title, body = initial["title"][:500], useful_body(initial["body"][:3600])
    values = {}
    for span, weight in [(body, 0.45), (title, 2.6)]:
        for w, n in Counter(keywords(span)).items():
            values[w] = max(
                values.get(w, 0),
                weight * (1 + 0.22 * min(n - 1, 3)) * (1.5 if w.startswith("=") else 1),
            )
    return values


def summarize(raw):
    if b"\0" in raw:
        return None
    try:
        code = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    # Preserve frequent implementation identifiers while bounding enormous generated files.
    content = Counter(keywords(code[:160_000]))
    symbols = set(keywords(" ".join(DEFINITION.findall(code))))
    return content, symbols


def only_source(path):
    return is_source(path) and not any(
        part.lower()
        in {"node_modules", "third_party", "vendor", "dist", "generated", "examples"}
        for part in path.split("/")
    )


class RepairIndex:
    def __init__(self, store):
        self.store = store
        self.blobs = OrderedDict()
        self.commits = OrderedDict()

    def documents(self, sha, deadline):
        entries = [
            (p, oid, size)
            for p, oid, size in self.store.entries(sha, deadline)
            if only_source(p)
        ]
        missing = {oid: size for _, oid, size in entries if oid not in self.blobs}
        for start in range(0, len(missing), 64):
            batch = list(missing)[start : start + 64]
            data = io.BytesIO(
                self.store.git(
                    ["cat-file", "--batch"],
                    deadline,
                    b"".join(i + b"\n" for i in batch),
                )
            )
            for oid in batch:
                size = missing[oid]
                if data.readline().split() != [oid, b"blob", str(size).encode()]:
                    raise ValueError("Inconsistent historical blob header.")
                raw = data.read(size)
                if len(raw) != size or data.read(1) != b"\n":
                    raise ValueError("Truncated historical blob.")
                self.blobs[oid] = summarize(raw)
        docs = {}
        for path, oid, _ in entries:
            if self.blobs[oid] is not None:
                term_counts, symbols = self.blobs[oid]
                docs[path] = (oid, term_counts, symbols, set(keywords(path)))
        while len(self.blobs) > 1800:
            self.blobs.popitem(last=False)
        return docs

    def past_changes(self, sha, docs, deadline):
        raw = self.store.git(
            [
                "log",
                "--first-parent",
                "--no-renames",
                "--no-notes",
                "--no-show-signature",
                "--no-ext-diff",
                "--no-textconv",
                "--diff-merges=first-parent",
                "-n",
                "1000",
                "--format=%x1e%H%x00%s%x00",
                "--name-only",
                "-z",
                sha,
                "--",
            ],
            deadline,
        )
        changes = []
        for block in raw.split(b"\x1e"):
            parts = block.split(b"\0", 2)
            if len(parts) != 3 or not re.fullmatch(rb"[0-9a-f]{40}", parts[0]):
                continue
            subject = parts[1].decode("utf-8", errors="replace")
            if re.match(
                r"^(?:chore|release|build\(deps|bump|version packages|revert|merge branch)\b",
                subject,
                re.I,
            ):
                continue
            paths = []
            for item in parts[2].strip(b"\0\n").split(b"\0"):
                path = item.decode("utf-8", errors="replace")
                if path in docs and path not in paths:
                    paths.append(path)
            if 0 < len(paths) <= 8:
                terms = set(keywords(re.sub(r"\(#\d+\)\s*$", "", subject)))
                if terms:
                    changes.append((terms, paths))
        return changes

    def snapshot(self, sha, deadline):
        if sha not in self.commits:
            docs = self.documents(sha, deadline)
            changes = self.past_changes(sha, docs, deadline)
            self.commits[sha] = (docs, changes)
            if len(self.commits) > 2:
                self.commits.popitem(last=False)
        return self.commits[sha]

    def retrieve(self, when, initial, prior, deadline):
        revision = self.store.revision(when)
        docs, changes = self.snapshot(revision["commit"], deadline)
        q = query_fields(initial)
        if not q or not docs:
            return revision, []
        used = {
            k
            for k in q
            if any(k in counts or k in pw for _, counts, _, pw in docs.values())
        }
        idfs = {
            k: math.log1p(
                (len(docs) + 0.5)
                / (sum(k in c or k in pw for _, c, _, pw in docs.values()) + 0.5)
            )
            for k in used
        }
        initial_text = (
            initial["title"] + "\n" + useful_body(initial["body"][:3600])
        ).casefold()
        direct = {}
        code = {}
        for path, (_, counts, symbols, path_words) in docs.items():
            check_time(deadline)
            direct[path] = (
                path.casefold() in initial_text
                or len(PurePosixPath(path).stem) > 3
                and PurePosixPath(path).name.casefold() in initial_text
            )
            value = 0.0
            size = min(3.0, len(counts) / 300)
            for term in used:
                n = counts[term]
                if n or term in path_words:
                    per_term = (
                        2 * n / (n + 1.0 + size)
                        + 3.5 * (term in symbols)
                        + 8 * (term in path_words)
                    )
                    value += q[term] * idfs[term] * per_term
            if value > 0:
                code[path] = value
        df = Counter(w for words, _ in changes for w in words if w in q)
        old_scores = []
        for i, (terms, paths) in enumerate(changes):
            common = q.keys() & terms
            if common:
                value = sum(
                    q[w] * math.log1p((len(changes) + 1) / (df[w] + 0.5))
                    for w in sorted(common)
                )
                old_scores.append((value / math.sqrt(3 + len(terms)), i, paths))
        history = defaultdict(float)
        for rank, (val, _, paths) in enumerate(
            sorted(old_scores, key=lambda x: (-x[0], x[1]))[:22], 1
        ):
            for path in paths:
                history[path] += val / (math.sqrt(len(paths)) * (2 + rank) ** 0.85)
        code_r = {
            p: i for i, p in enumerate(sorted(code, key=lambda p: (-code[p], p)), 1)
        }
        hist_r = {
            p: i
            for i, p in enumerate(sorted(history, key=lambda p: (-history[p], p)), 1)
        }
        prior_r = {f["path"]: i for i, f in enumerate(prior, 1)}
        proposals = []
        for path in set(list(code_r)[:8]) | set(list(hist_r)[:8]) | set(prior_r):
            if path not in docs:
                continue
            c = code_r.get(path, 1000)
            h = hist_r.get(path, 1000)
            b = prior_r.get(path)
            weight = (1 / (0.65 + 0.35 * c) if c <= 16 else 0) + (
                1.15 / (0.5 + 0.5 * h) if h <= 16 else 0
            )
            weight += 2.5 * direct[path] + (0.90 / b if b else 0)
            agreement = c <= 6 and h <= 6
            if b or direct[path] or (weight >= 1.38 and agreement):
                proposals.append((path, weight, agreement or direct[path]))
        proposals.sort(key=lambda r: (-r[1], r[0]))
        return revision, proposals

    def anchor(self, revision, path, initial, deadline):
        docs, _ = self.snapshot(revision["commit"], deadline)
        oid = docs[path][0]
        lines = (
            self.store.git(["cat-file", "blob", oid.decode("ascii")], deadline)
            .decode("utf-8")
            .splitlines()
        )
        q = query_fields(initial)
        best, number = -1, 1
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            matches = q.keys() & set(keywords(line[:600]))
            score = sum(q[w] for w in sorted(matches)) * (
                1.4 if DEFINITION.search(line) else 1
            )
            if score > best:
                best, number = score, i
        return number
