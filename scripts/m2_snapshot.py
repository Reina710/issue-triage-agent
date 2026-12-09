"""Read regular Git blobs at an independently observed default-branch update."""

import io
import os
import re
import subprocess
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

from m2_search import check_time, hybrid, terms

CODE = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue"}
DOC = {".md", ".mdx", ".rst", ".txt"}
MAX_BLOB = 512 * 1024
PARSE_LOCK = Lock()


def safe_path(path):
    parts = path.split("/")
    if (
        not path
        or len(path) > 320
        or any(ord(c) < 32 or c in '\\:*?"<>|' for c in path)
        or any(
            not p
            or p in {".", ".."}
            or p.casefold() == ".git"
            or p.endswith((".", " "))
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?", p)
            for p in parts
        )
    ):
        raise ValueError("A regular repository-relative file path is required.")
    return path


def is_doc(path):
    name = PurePosixPath(path)
    return name.name.casefold().startswith("readme") or (
        name.suffix.casefold() in DOC and any(s in {"doc", "docs"} for s in name.parts[:-1])
    )


@lru_cache(maxsize=5)
def parser_for(suffix):
    import tree_sitter_javascript
    import tree_sitter_python
    import tree_sitter_typescript
    from tree_sitter import Language, Parser

    if suffix in {".py", ".pyi"}:
        grammar = tree_sitter_python.language()
    elif suffix == ".tsx":
        grammar = tree_sitter_typescript.language_tsx()
    elif suffix in {".ts", ".mts", ".cts"}:
        grammar = tree_sitter_typescript.language_typescript()
    elif suffix in {".js", ".jsx", ".mjs", ".cjs"}:
        grammar = tree_sitter_javascript.language()
    else:
        return None
    return Parser(Language(grammar))


def symbol_line(path, content, query, deadline):
    parser = parser_for(path.suffix)
    if parser is None:
        return None
    with PARSE_LOCK:
        nodes = [parser.parse(content).root_node]
    while nodes:
        check_time(deadline)
        node = nodes.pop()
        if node.type.endswith(("_definition", "_declaration", "_declarator")):
            name = node.child_by_field_name("name")
            if name and name.text.decode(errors="replace").casefold() == query.casefold():
                return name.start_point.row + 1
        nodes.extend(reversed(node.named_children))
    return None


class Snapshots:
    def __init__(self, git_dir, events, cache, encoder):
        self.git_dir = git_dir
        self.events = sorted(events, key=lambda row: (row["timestamp"], row["id"]))
        self.times = [row["timestamp"] for row in self.events]
        self.cache = cache
        self.encoder = encoder

    def revision(self, as_of):
        i = bisect_left(self.times, as_of)
        if i == 0:
            raise LookupError("No earlier branch update.")
        latest = self.events[i - 1]
        if i < len(self.events) and self.events[i]["before"] != latest["after"]:
            raise LookupError("The branch history has a gap spanning this time.")
        if latest["activity_type"] == "branch_deletion" or not re.fullmatch(
            r"(?!0{40})[0-9a-f]{40}", latest["after"]
        ):
            raise LookupError("No verified branch snapshot before this issue.")
        return {"commit": latest["after"], "observed_at": latest["timestamp"], "activity_id": latest["id"]}

    def git(self, args, deadline, data=None):
        check_time(deadline)
        result = subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", "--git-dir", str(self.git_dir), *args],
            input=data,
            capture_output=True,
            timeout=max(0.01, deadline - monotonic()),
        )
        if result.returncode:
            raise LookupError("The requested Git object is unavailable in the local mirror.")
        return result.stdout

    def entries(self, sha, deadline, path=None):
        args = ["ls-tree", "-rlz", "--full-tree", sha]
        if path is not None:
            args.extend(["--", safe_path(path)])
        for entry in self.git(args, deadline).split(b"\0"):
            if not entry:
                continue
            header, raw_name = entry.split(b"\t", 1)
            mode, kind, oid, size = header.split()
            if mode not in {b"100644", b"100755"} or kind != b"blob" or int(size) > MAX_BLOB:
                continue
            try:
                name = safe_path(raw_name.decode())
            except (UnicodeDecodeError, ValueError):
                continue
            yield name, oid, int(size)

    def read_file(self, revision, path, start, end, deadline):
        if not 1 <= start <= end <= start + 79:
            raise ValueError("Select one to eighty consecutive lines.")
        item = next(self.entries(revision["commit"], deadline, path), None)
        if not item or item[0] != path:
            raise LookupError("No readable regular file at that path in this snapshot.")
        raw = self.git(["cat-file", "blob", item[1].decode()], deadline)
        if b"\0" in raw:
            raise ValueError("Only text files can be read.")
        lines = raw.decode("utf-8", errors="strict").splitlines()
        end = min(end, len(lines))
        if start > end:
            raise LookupError("The starting line is outside this file.")
        selected = []
        size = 0
        for line in lines[start - 1 : end]:
            piece = line[:500]
            if size + len(piece.encode()) > 5000:
                break
            size += len(piece.encode())
            selected.append(piece)
        last = start + len(selected) - 1
        return {
            **revision,
            "path": path,
            "start": start,
            "end": last,
            "lines": selected,
            "ref": f"{path}:{start}-{last}",
        }

    def materialize(self, sha, deadline):
        target = self.cache / sha
        if (target / ".ready").is_file():
            return target
        self.cache.mkdir(parents=True, exist_ok=True)
        entries = [
            (name, oid, size)
            for name, oid, size in self.entries(sha, deadline)
            if is_doc(name) or PurePosixPath(name).suffix in CODE
        ]
        with TemporaryDirectory(dir=self.cache) as staging:
            root = Path(staging) / "tree"
            root.mkdir()
            for i in range(0, len(entries), 100):
                batch = entries[i : i + 100]
                buf = io.BytesIO(
                    self.git(["cat-file", "--batch"], deadline, b"".join(oid + b"\n" for _, oid, _ in batch))
                )
                for name, oid, size in batch:
                    if buf.readline().split() != [oid, b"blob", str(size).encode()]:
                        raise ValueError("Unexpected blob metadata in the requested snapshot.")
                    raw = buf.read(size)
                    if len(raw) != size or buf.read(1) != b"\n":
                        raise ValueError("Incomplete Git blob.")
                    if b"\0" not in raw:
                        file = root / name
                        file.parent.mkdir(parents=True, exist_ok=True)
                        with file.open("xb") as stream:
                            stream.write(raw)
            (root / ".ready").touch()
            try:
                root.rename(target)
            except OSError:
                if not (target / ".ready").is_file():
                    raise
        return target

    def code(self, revision, query, limit, deadline):
        root = self.materialize(revision["commit"], deadline)
        words = list(dict.fromkeys([query, *re.findall(r"[\w$]{2,}", query)]))[:6]
        args = ["rg", "--no-config", "--no-ignore", "--hidden", "-ilF", "-0"]
        for word in words:
            args.extend(["-e", word])
        result = subprocess.run(
            [*args, "--", "."], cwd=root, capture_output=True, timeout=max(0.01, deadline - monotonic())
        )
        if result.returncode not in (0, 1):
            raise OSError("ripgrep could not read this snapshot.")
        paths = [Path(os.fsdecode(raw)).as_posix() for raw in result.stdout.split(b"\0") if raw]
        paths = sorted(
            (path for path in paths if PurePosixPath(path).suffix in CODE),
            key=lambda p: (
                any(s in {"tests", "test", "playground"} for s in PurePosixPath(p).parts),
                query.casefold() not in p.casefold(),
                p,
            ),
        )
        hits = []
        for path in paths[:36]:
            check_time(deadline)
            file = root / path
            raw = file.read_bytes()
            lines = raw.decode(errors="replace").splitlines()
            symbol = symbol_line(file, raw, query, deadline)
            line = symbol or next(
                (i for i, text in enumerate(lines, 1) if any(w.casefold() in text.casefold() for w in words)),
                None,
            )
            if line:
                start, end = max(1, line - 1), min(len(lines), line + 1)
                hits.append(
                    {
                        "path": path,
                        "line": line,
                        "match": "symbol" if symbol else "text",
                        "ref": f"{path}:{start}-{end}",
                        "context": [s[:200] for s in lines[start - 1 : end]],
                    }
                )
        hits.sort(key=lambda hit: hit["match"] != "symbol")
        return {**revision, "hits": hits[:limit]}

    def docs(self, revision, query, limit, deadline):
        root = self.materialize(revision["commit"], deadline)
        paths = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and is_doc(p.relative_to(root).as_posix())
        )
        descriptions = []
        indexes = []
        excerpts = []
        for path in paths:
            check_time(deadline)
            with (root / path).open(encoding="utf-8", errors="replace") as stream:
                text = stream.read(2000)
            heading = next((s.lstrip("# ").strip() for s in text.splitlines() if s.startswith("#")), "")
            descriptions.append(f"{path} {heading}".strip())
            indexes.append(terms(f"{path} {heading} {text}"))
            excerpts.append(text.splitlines()[:3])
        if not paths:
            return {**revision, "hits": []}
        vectors = self.encoder.vectors([*descriptions, query], deadline)
        ranked = hybrid(query, list(range(len(paths))), indexes, vectors[:-1], vectors[-1], limit, deadline)
        hits = [
            {
                "path": paths[i],
                "ref": f"{paths[i]}:1-{max(1, len(excerpts[i]))}",
                "context": [line[:200] for line in excerpts[i]],
                "ranks": ranks,
            }
            for i, ranks in ranked
        ]
        return {**revision, "hits": hits}
