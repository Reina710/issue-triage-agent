import sys
from collections import Counter
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from explicit_source import ExplicitSourceIndex, mentions, resolve_paths
from repair_history import RepairIndex, keywords


def test_resolve_a_windows_stack_frame_and_ambiguous_relative_paths():
    repo = "example/project"
    text = {
        "title": "Unexpected error",
        "body": (
            'File "C:\\venv\\Lib\\site-packages\\pydantic\\_internal\\_fields.py", line 24\n'
            "See src/index.ts, utils.ts and https://github.com/someone/another/blob/main/src/other.ts"
        ),
    }
    paths = [
        "pydantic/_internal/_fields.py",
        "packages/a/src/index.ts",
        "packages/b/src/index.ts",
        "src/other.ts",
    ]
    assert resolve_paths(mentions(text, repo), paths) == [paths[0]]
    text["body"] = (
        "See https://github.com/example/project/blob/main/packages/b/src/index.ts#L20"
    )
    assert resolve_paths(mentions(text, repo), paths) == [paths[2]]


def test_source_named_outside_either_top_eight_is_recovered(monkeypatch):
    target = "pkg/submodule/_rare.py"
    noise = [f"src/src_{i}.py" for i in range(20)]
    snapshot = SimpleNamespace(revision=lambda _: {"commit": "a" * 40})
    words = keywords(
        "widget adapter migration parser renderer alias registry namespace extension transform plugin schema binding"
    )
    docs = {p: (b"unused", Counter(words), set(words), set(keywords(p))) for p in noise}
    docs[target] = (b"unused", Counter(), set(), set(keywords(target)))
    monkeypatch.setattr(RepairIndex, "snapshot", lambda *args: (docs, []))
    text = {"title": " ".join(words), "body": target}
    prior = [{"path": noise[0]}]
    _, original = RepairIndex(snapshot).retrieve("2025", text, prior, monotonic() + 2)
    assert all(row[0] != target for row in original)
    index = ExplicitSourceIndex(snapshot, "e/p")
    _, ranked = index.retrieve("2025", text, prior, monotonic() + 2)
    assert ranked[0][0] == target and ranked[1:] == original
    _, unchanged = index.retrieve(
        "2025", {"title": "_rare.py", "body": ""}, [], monotonic() + 2
    )
    _, baseline = RepairIndex(snapshot).retrieve(
        "2025", {"title": "_rare.py", "body": ""}, [], monotonic() + 2
    )
    assert unchanged == baseline
