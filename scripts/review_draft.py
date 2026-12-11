"""Review one triage draft at a trusted terminal and export only the confirmed local copy."""

import argparse
import json
import os
import re
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from m2_tools import canonical


def proposal(repo, issue, text):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or type(issue) is not int or issue < 1:
        raise ValueError("Invalid review destination.")
    if not isinstance(text, str) or not text.strip() or len(text) > 1200:
        raise ValueError("Invalid reply draft.")
    return {"action": "review_reply_draft", "repo": repo, "issue": issue, "text": text}


def fingerprint(draft):
    return sha256(canonical(draft)).hexdigest()


def reviewed_export(draft, approved, destination):
    digest = fingerprint(draft)
    if approved != "APPROVE " + digest[:12]:
        return False
    record = json.dumps({"draft": draft, "sha256": digest}, ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(record.encode())
        except BaseException:
            handle.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        # Publish the complete bytes once. An existing approved record cannot be overwritten.
        os.link(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("result", type=Path)
    p.add_argument("--repo", required=True)
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        p.error("Review the draft and confirm it in an interactive terminal.")
    raw = json.loads(a.result.read_text(encoding="utf8"))
    draft = proposal(a.repo, a.issue, raw["answer"]["reply_draft"])
    # Escape control characters, bidi controls and newlines before displaying untrusted text.
    print(json.dumps(draft, ensure_ascii=True, indent=2), file=sys.stderr)
    challenge = "APPROVE " + fingerprint(draft)[:12]
    print(f"To export this exact local draft, enter {challenge}", file=sys.stderr)
    if not reviewed_export(draft, input(), a.output):
        raise SystemExit("Draft was declined.")


if __name__ == "__main__":
    main()
