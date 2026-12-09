"""Schema-checked, repository- and time-bound historical tools for triage."""

import json
import subprocess
from datetime import datetime
from time import monotonic

from jsonschema import Draft202012Validator
from m2_search import IssueIndex, check_time
from m2_snapshot import Snapshots

AS_OF = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"}
QUERY = {"type": "string", "minLength": 2, "maxLength": 220}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 10}
PATH = {"type": "string", "minLength": 1, "maxLength": 320}
LINE = {"type": "integer", "minimum": 1, "maximum": 1_000_000}


def specification(description, required, **properties):
    return {
        "description": description,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"as_of": AS_OF, **properties},
            "required": ["as_of", *required],
        },
    }


TOOLS = {
    "search_issues": specification(
        "Search earlier issue titles using BM25 and BGE-M3. Optional raw repository label.",
        ["query"],
        query=QUERY,
        limit=LIMIT,
        label={"type": "string", "maxLength": 100},
    ),
    "read_issue": specification(
        "Read historical issue text and the earliest visible comments.",
        ["issue"],
        issue=LINE,
        comments={"type": "integer", "minimum": 0, "maximum": 8},
    ),
    "search_code": specification(
        "Find literal text or named definitions in the verified branch snapshot.",
        ["query"],
        query=QUERY,
        limit=LIMIT,
    ),
    "read_file": specification(
        "Read an inclusive line range in a historical regular text file.",
        ["path", "start", "end"],
        path=PATH,
        start=LINE,
        end=LINE,
    ),
    "search_docs": specification(
        "Search historical README and documentation by topic.", ["query"], query=QUERY, limit=LIMIT
    ),
}
VALIDATORS = {name: Draft202012Validator(tool["parameters"]) for name, tool in TOOLS.items()}


def canonical(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


class Repository:
    def __init__(self, issues, snapshots, repo):
        self.issues = issues
        self.snapshots = snapshots
        self.repo = repo

    @classmethod
    def load(cls, folder, repo, encoder):
        slug = repo.replace("/", "_")
        history = folder / "histories" / f"{slug}.jsonl"
        with history.open(encoding="utf-8") as handle:
            issues = IssueIndex([json.loads(line) for line in handle], encoder)
        activity = json.loads((folder / "activity" / f"{slug}.json").read_text(encoding="utf-8"))
        snapshot = Snapshots(folder / f"{slug}.git", activity["events"], folder / "trees" / slug, encoder)
        return cls(issues, snapshot, repo)


class Tools:
    def __init__(self, repository, as_of, seconds=30):
        datetime.strptime(as_of, "%Y-%m-%dT%H:%M:%SZ")
        self.repository = repository
        self.as_of = as_of
        self.seconds = seconds

    def call(self, name, args, deadline=None):
        if name not in VALIDATORS:
            return self.error("unknown_tool")
        if not VALIDATORS[name].is_valid(args):
            return self.error("invalid_arguments")
        if args["as_of"] != self.as_of:
            return self.error("time_scope_mismatch")
        deadline = min(monotonic() + self.seconds, deadline if deadline is not None else float("inf"))
        try:
            check_time(deadline)
            limit = args.get("limit", 5)
            if name == "search_issues":
                hits = self.repository.issues.search(
                    args["query"], self.as_of, limit, args.get("label"), deadline
                )
                data = {"hits": hits}
            elif name == "read_issue":
                data = self.repository.issues.read(args["issue"], self.as_of, args.get("comments", 4))
            else:
                store = self.repository.snapshots
                revision = store.revision(self.as_of)
                if name == "search_code":
                    data = store.code(revision, args["query"], limit, deadline)
                elif name == "search_docs":
                    data = store.docs(revision, args["query"], limit, deadline)
                else:
                    data = store.read_file(revision, args["path"], args["start"], args["end"], deadline)
            check_time(deadline)
            result = {"ok": True, "repo": self.repository.repo, "as_of": self.as_of, "data": data}
            while len(canonical(result)) > 12_000 and data.get("hits"):
                data["hits"].pop()
                result["truncated"] = True
            if len(canonical(result)) > 12_000:
                return self.error("output_limit")
            return result
        except (TimeoutError, subprocess.TimeoutExpired):
            return self.error("timeout")
        except LookupError:
            return self.error("historical_data_unavailable")
        except (ValueError, UnicodeError):
            return self.error("invalid_input_or_nontext")
        except OSError:
            return self.error("local_tool_unavailable")

    @staticmethod
    def error(code):
        return {"ok": False, "error": {"code": code}}
