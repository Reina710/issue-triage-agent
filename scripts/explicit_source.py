"""Recover an explicitly named, unique source path from the issue's historical tree."""

import re
from urllib.parse import unquote, urlsplit

from repair_history import RepairIndex, only_source

SUFFIX = r"(?:pyi?|[cm]?[jt]sx?)"
FILE = re.compile(
    r"(?<![\w.$/-])/?(?P<path>(?:[\w@.-]+/)+[\w$.-]+\." + SUFFIX + r")(?![\w/-]|\.[\w.])", re.I
)
URL = re.compile(r"https?://[^\s<>()\x22\x27\x60]+", re.I)


def mentions(initial, repo):
    def link(m):
        try:
            u = urlsplit(m[0])
        except ValueError:
            return " "
        parts = u.path.strip("/").split("/", 4)
        if (
            u.netloc.casefold() == "github.com"
            and len(parts) == 5
            and parts[2] == "blob"
            and "/".join(parts[:2]).casefold() == repo.casefold()
        ):
            return " " + unquote(parts[4]) + " "
        return " "

    text = URL.sub(
        link, initial["title"][:500] + "\n" + initial["body"][:3600]
    ).replace("\\", "/")
    out = []
    for m in FILE.finditer(text):
        parts = tuple(p.casefold() for p in m["path"].split("/") if p not in {"", "."})
        if len(parts) >= 2 and ".." not in parts:
            out.append(parts)
    return list(dict.fromkeys(out))


def resolve_paths(names, paths):
    source = [(p, tuple(p.casefold().split("/"))) for p in paths if only_source(p)]
    out = []
    for name in names:
        matches = []
        for path, parts in source:
            if parts[-1] != name[-1]:
                continue
            if name == parts:
                strength = (3, len(parts))
            elif (
                len(parts) >= 2
                and len(name) >= len(parts)
                and name[-len(parts) :] == parts
            ):
                strength = (2, len(parts))
            elif (
                len(name) >= 2
                and len(parts) > len(name)
                and parts[-len(name) :] == name
            ):
                strength = (1, len(name))
            else:
                continue
            matches.append((strength, path))
        if matches:
            best = max(v for v, _ in matches)
            choices = [p for v, p in matches if v == best]
            if len(choices) == 1 and choices[0] not in out:
                out.append(choices[0])
    return out


class ExplicitSourceIndex(RepairIndex):
    def __init__(self, store, repo):
        super().__init__(store)
        self.repo = repo

    def retrieve(self, when, initial, prior, deadline):
        revision, candidates = super().retrieve(when, initial, prior, deadline)
        names = mentions(initial, self.repo)
        if not names:
            return revision, candidates
        docs, _ = self.snapshot(revision["commit"], deadline)
        named = resolve_paths(names, docs)
        if not named:
            return revision, candidates
        highest = max((w for _, w, _ in candidates), default=0)
        picks = [(p, highest + len(named) - i, True) for i, p in enumerate(named)]
        return revision, picks + [v for v in candidates if v[0] not in named]
