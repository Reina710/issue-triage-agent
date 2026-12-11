import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from m2_collect import history
from m2_search import IssueIndex
from m2_snapshot import Snapshots
from m2_tools import Repository, Tools

EARLY = "2026-01-01T00:00:00Z"
CUTOFF = "2026-02-01T00:00:00Z"
LATE = "2026-03-01T00:00:00Z"


class FixtureEncoder:
    def vectors(self, texts, deadline=None):
        return np.array(
            [[1, int("apple" in s.lower()), int("book" in s.lower())] for s in texts], dtype="float32"
        )


def command(folder, *args, data=None):
    return (
        subprocess.run(["git", *args], cwd=folder, input=data, capture_output=True, check=True)
        .stdout.decode()
        .strip()
    )


class ToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        base = Path(cls.temp.name)
        tree = base / "repo"
        tree.mkdir()
        command(tree, "init")
        command(tree, "config", "user.name", "Fixture")
        command(tree, "config", "user.email", "fixture@example.test")
        (tree / "app.py").write_text("def apple():\n    return 1\n")
        (tree / "README.md").write_text("# Book\nUse apple.\n")
        command(tree, "add", "app.py", "README.md")
        oid = command(tree, "hash-object", "-w", "--stdin", data=b"../elsewhere")
        command(tree, "update-index", "--add", "--cacheinfo", f"120000,{oid},link.py")
        command(tree, "commit", "-m", "First")
        cls.early_sha = command(tree, "rev-parse", "HEAD")
        (tree / "app.py").write_text("def future_function():\n    return 2\n")
        command(tree, "add", "app.py")
        command(tree, "commit", "-m", "Later")
        events = [
            {"timestamp": when, "id": i, "after": sha, "before": cls.early_sha, "activity_type": "push"}
            for i, (when, sha) in enumerate(
                [(EARLY, cls.early_sha), (CUTOFF, command(tree, "rev-parse", "HEAD"))]
            )
        ]
        model = FixtureEncoder()
        rows = [
            {
                "number": n,
                "created": when,
                "titles": [[when, "apple book"], [LATE, "later title"]],
                "changes": [[EARLY, "LabeledEvent", "bug"], [CUTOFF, "ClosedEvent", None]],
                "body_since": LATE,
                "body": "later body",
                "comments": [
                    [EARLY, EARLY, "Hi @owner"],
                    [EARLY, LATE, "edited later"],
                    [CUTOFF, CUTOFF, "late"],
                ],
            }
            for n, when in [(1, EARLY), (2, CUTOFF)]
        ]
        store = Snapshots(tree / ".git", events, base / "cache", model)
        cls.repository = Repository(IssueIndex(rows, model), store, "local/example")
        cls.tools = Tools(cls.repository, CUTOFF)

    def call_tool(self, name, **args):
        return self.tools.call(name, {"as_of": CUTOFF, **args})

    def test_historical_issue_state_and_anonymized_comments(self):
        read = self.call_tool("read_issue", issue=1)["data"]
        self.assertEqual(read["state"], "open")
        self.assertEqual(read["title"], "apple book")
        self.assertIsNone(read["body"])
        self.assertEqual(read["comments"], [{"created_at": EARLY, "text": "Hi [user]"}])
        self.assertFalse(self.call_tool("read_issue", issue=2)["ok"])
        hits = self.call_tool("search_issues", query="apple", label="bug")["data"]["hits"]
        self.assertEqual([hit["issue"] for hit in hits], [1])
        self.assertEqual(hits[0]["ranks"]["dense_rank"], 1)
        self.assertEqual(self.call_tool("search_issues", query="apple", label="future")["data"]["hits"], [])

    def test_read_file_and_search_exclude_same_time_branch_change(self):
        read = self.call_tool("read_file", path="app.py", start=1, end=3)["data"]
        self.assertEqual((read["commit"], read["lines"][0]), (self.early_sha, "def apple():"))
        result = self.call_tool("search_code", query="apple")
        self.assertTrue(result["ok"], result)
        hits = result["data"]["hits"]
        self.assertEqual((hits[0]["path"], hits[0]["match"], hits[0]["line"]), ("app.py", "symbol", 1))
        self.assertEqual(self.call_tool("search_code", query="future_function")["data"]["hits"], [])
        docs = self.call_tool("search_docs", query="book")["data"]
        self.assertEqual((docs["commit"], docs["hits"][0]["path"]), (self.early_sha, "README.md"))

    def test_authority_schema_paths_and_deadline(self):
        self.assertEqual(
            self.tools.call("read_issue", {"as_of": LATE, "issue": 1})["error"]["code"], "time_scope_mismatch"
        )
        for args in ({"as_of": CUTOFF, "issue": True}, {"as_of": CUTOFF, "issue": 1, "repo": "other"}):
            self.assertEqual(self.tools.call("read_issue", args)["error"]["code"], "invalid_arguments")
        for path in ("../private", "C:/outside", "link.py", ".git/config"):
            self.assertFalse(self.call_tool("read_file", path=path, start=1, end=2)["ok"])
        self.assertFalse(self.call_tool("read_file", path="app.py", start=80, end=3)["ok"])
        self.assertEqual(self.call_tool("run_repro", command="test")["error"]["code"], "unknown_tool")
        response = self.tools.call("search_docs", {"as_of": CUTOFF, "query": "book"}, deadline=monotonic() - 1)
        self.assertEqual(response["error"]["code"], "timeout")
        with self.assertRaises(LookupError):
            self.repository.snapshots.revision(EARLY)

    def test_collector_preserves_first_title_without_using_current_edited_body(self):
        node = {
            "id": "x",
            "number": 4,
            "createdAt": EARLY,
            "lastEditedAt": LATE,
            "title": "later",
            "body": "later body",
            "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "timelineItems": {
                "nodes": [
                    {
                        "__typename": "RenamedTitleEvent",
                        "createdAt": LATE,
                        "currentTitle": "later",
                        "previousTitle": "first",
                    }
                ],
                "pageInfo": {"hasNextPage": False},
            },
        }
        row = history(None, node)
        result = IssueIndex([row], FixtureEncoder()).read(4, CUTOFF, 4)
        self.assertEqual((result["title"], result["body"]), ("first", None))

    def test_branch_gap_or_deletion_cannot_supply_code(self):
        early = {"timestamp": EARLY, "id": 1, "after": "a" * 40, "before": "b" * 40, "activity_type": "push"}
        future = {"timestamp": LATE, "id": 2, "after": "d" * 40, "before": "c" * 40, "activity_type": "push"}
        with self.assertRaises(LookupError):
            Snapshots(None, [early, future], None, None).revision(CUTOFF)
        with self.assertRaises(LookupError):
            Snapshots(None, [{**early, "activity_type": "branch_deletion"}], None, None).revision(CUTOFF)
