import sys
from pathlib import Path
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from explicit_source import ExplicitSourceIndex, mentions, resolve_paths
from repair_history import RepairIndex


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
    original = [(n, 4 - i / 10, True) for i, n in enumerate(noise[:8])]
    monkeypatch.setattr(
        RepairIndex, "retrieve", lambda *args: ({"commit": "a" * 40}, original)
    )
    index = ExplicitSourceIndex(None, "e/p")
    monkeypatch.setattr(
        index, "snapshot", lambda *args: (dict.fromkeys([target, *noise]), [])
    )
    _, ranked = index.retrieve(
        "2025", {"title": "traceback", "body": target}, [], monotonic() + 2
    )
    assert ranked[0][0] == target and ranked[1:] == original
    _, unchanged = index.retrieve(
        "2025", {"title": "_rare.py", "body": ""}, [], monotonic() + 2
    )
    assert unchanged == original
