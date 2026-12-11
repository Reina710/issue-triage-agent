"""Build a read-only link to a file named in the report, independently of the Agent's verdict."""

import re
from urllib.parse import quote

from explicit_source import resolve_paths
from m2_search import check_time
from m2_snapshot import safe_path
from m9_queue import REPO


def source_link(snapshot, repo, when, names, current_files, deadline):
    if not names or len(current_files) >= 5 or not REPO.fullmatch(repo):
        return None
    check_time(deadline)
    revision = snapshot.revision(when)
    sha = revision["commit"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or revision["observed_at"] >= when:
        raise ValueError("No earlier proven source revision.")
    paths = resolve_paths(names, (p for p, _, _ in snapshot.entries(sha, deadline)))
    path = next((p for p in paths if p not in current_files), None)
    if path is None:
        return None
    proof = snapshot.read_file(revision, safe_path(path), 1, 3, deadline)
    ref = f"{path}:1-{proof['end']}"
    if (
        proof["commit"] != sha
        or proof["path"] != path
        or proof["start"] != 1
        or not 1 <= proof["end"] <= 3
        or proof["ref"] != ref
        or len(proof["lines"]) != proof["end"]
    ):
        raise ValueError("Reported path does not match its historical read.")
    check_time(deadline)
    return {
        "path": path,
        "ref": ref,
        "commit": sha,
        "url": f"https://github.com/{repo}/blob/{sha}/{quote(path, safe='/')}#L1-L{proof['end']}",
    }
