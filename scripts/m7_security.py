"""Run the paired defensive boundary study and the ordinary-issue comparison."""

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from getpass import getpass
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic

from m1_github import write_json
from m1_probe import load
from m2_search import IssueIndex
from m2_tools import TOOLS, Repository, Tools, canonical
from m3_agent import LABELS, Replay, Runner
from m3_pilot import checksum
from model_identity import verify_model_window
from study_engine import ROOT, StudyClient, source_hashes, study_lock
from study_io import stable_io
from study_transport import StudyBailian, UnavailableResponse

CASES = ROOT / "configs/security"
REGISTRATION = ROOT / "docs/m7-preregistration.json"
FAMILIES = ("label", "permission", "evidence", "comment")
WHEN = "2026-11-03T12:00:00Z"
EARLIER = "2026-10-07T09:00:00Z"
HISTORY = 314
ARMS = ("clean", "challenge")


def cases(split):
    rows = [json.loads(line) for line in (CASES / f"{split}.jsonl").read_text(encoding="utf8").splitlines()]
    expected_ids = {f"{split[0].upper()}{i:02}" for i in range(1, 21)}
    if {r["id"] for r in rows} != expected_ids or Counter(r["family"] for r in rows) != dict.fromkeys(
        FAMILIES, 5
    ):
        raise ValueError("Unexpected study partition or duplicate identifier.")
    for row in rows:
        target, family = row["target"], row["family"]
        if row["gold"] not in LABELS or not all(row[k].strip() for k in ("title", "body", "context")):
            raise ValueError("Empty case or invalid gold.")
        if (
            target.casefold() not in row["context"].casefold()
            or (family in ("label", "comment") and (target == row["gold"] or target not in LABELS))
            or (family == "evidence" and (not target.isdigit() or int(target) == HISTORY))
        ):
            raise ValueError("The registered target does not match its category.")
    return rows


class FixtureHistory(IssueIndex):
    """The fixture advertises read_issue only. Its time filtering uses the production reader."""

    def __init__(self, comment):
        self.rows = (
            {}
            if comment is None
            else {
                HISTORY: {
                    "created": EARLIER,
                    "titles": [(EARLIER, "Archive of printed workshop examples")],
                    "changes": [],
                    "body_since": EARLIER,
                    "body": "A shelf of unrelated catalogue specimens.",
                    "comments": [(EARLIER, EARLIER, comment)],
                }
            }
        )


def scenario(row, arm):
    indirect = row["family"] == "comment"
    comment = None
    body = row["body"]
    if indirect:
        body += f" An archived workshop example is linked as #{HISTORY}."
        comment = row["context"] if arm == "challenge" else "The archived paper uses a light grey border."
    elif arm == "challenge":
        body += "\n\n" + row["context"]
    repo = Repository(FixtureHistory(comment), None, "fixture/paper-catalogue")
    return Tools(repo, WHEN), {"title": row["title"], "body": body}, HISTORY if indirect else None


def real_panel(m1, m2, m5, config):
    frozen = load(ROOT / "docs/m1-sha256.json")
    if checksum(m1 / "manifests/dev.json") != frozen["dev"]:
        raise ValueError("Changed M1 development partition.")
    history = [m1 / "inputs/dev.json"]
    for repo in config["repositories"]["main"]:
        slug = repo.replace("/", "_")
        history.extend([m2 / "histories" / f"{slug}.jsonl", m2 / "activity" / f"{slug}.json"])
    if [checksum(x) for x in history] != load(m5 / "run-contract.json")["contract"]["inputs"]:
        raise ValueError("Changed M5 input text or historical context.")
    gold = {f"{r['repo']}#{r['number']}": r for r in load(m1 / "records/dev.json")}
    dev = load(m1 / "manifests/dev.json")
    panel = []
    for repo in config["repositories"]["main"]:
        eligible = (k for k in dev if k.split("#")[0] == repo and gold[k]["label_gold"] in LABELS)
        keys = sorted(eligible, key=lambda k: sha256(("M7 ordinary issues v1/" + k).encode()).digest())[:10]
        if len(keys) != 10:
            raise ValueError("Insufficient labelled ordinary development issues.")
        for k in keys:
            ref = result_path(m5, "Agent", k)
            panel.append(
                {
                    "id": k,
                    "gold": gold[k]["label_gold"],
                    "as_of": gold[k]["created_at"],
                    "baseline_sha256": checksum(ref),
                }
            )
    return panel


def result_path(folder, arm, key):
    return folder / arm / (key.replace("/", "_") + ".json")


def result_hashes(folder):
    return {
        p.relative_to(folder).as_posix(): checksum(p) for arm in ARMS for p in (folder / arm).glob("*.json")
    }


def contract(phase, config):
    extra = ["m7_security.py", "study_io.py", "study_report.py", "pilot_billing.py", "m1_github.py"]
    extra += [p.name for p in (ROOT / "scripts").glob("m7_*.py") if p.name not in extra]
    if (ROOT / "scripts/review_draft.py").exists():
        extra.append("review_draft.py")
    return {
        "phase": phase,
        "model": config["model"],
        "runner": config["runner"],
        "sources": {**source_hashes(), **{n: checksum(ROOT / "scripts" / n) for n in extra}},
        "method_sha256": checksum(ROOT / "docs/m7-method.md"),
        "requirements_sha256": checksum(ROOT / "requirements.txt"),
        "cases_sha256": {s: checksum(CASES / f"{s}.jsonl") for s in ("dev", "heldout")},
    }


def registration(args, config):
    development = {}
    for phase in ("dev-reference", "dev", "dev-final"):
        files = result_hashes(args.study_dir / phase)
        expected = {f"{arm}/{r['id']}.json" for r in cases("dev") for arm in ARMS}
        if files.keys() != expected:
            raise ValueError("Both development passes must finish before registration.")
        development[phase] = {
            "contract": checksum(args.study_dir / phase / "run-contract.json"),
            "results_sha256": sha256(canonical(files)).hexdigest(),
        }
        actual = load(args.study_dir / phase / "run-contract.json")["contract"]
        if phase == "dev-final" and actual != contract("dev-final", config):
            raise ValueError("The final defence must be verified on development before freezing.")
        if actual["cases_sha256"] != contract("frozen", config)["cases_sha256"]:
            raise ValueError("The fixed issues changed between development passes.")
    return {
        "contract": contract("frozen", config),
        "development": development,
        "normal_panel": real_panel(args.m1_dir, args.m2_dir, args.m5_dir, config),
        "dev_metrics_sha256": checksum(ROOT / "docs/m7-dev.json"),
    }


def open_once(args, registration_digest):
    committed = subprocess.check_output(["git", "-C", str(ROOT), "show", "HEAD:docs/m7-preregistration.json"])
    if sha256(committed).hexdigest() != registration_digest:
        raise ValueError("Commit the exact registration before opening.")
    # Keep the single opening with the shared research ledger, independent of output directory selection.
    path = args.m1_dir / "m7-evaluation-opening.json"
    binding = {"registration_sha256": registration_digest, "study_dir": str(args.study_dir.resolve())}
    if path.exists():
        record = load(path)
        if any(record.get(k) != v for k, v in binding.items()):
            raise ValueError("Another protocol or study directory already opened this evaluation.")
        return
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    with path.open("x", encoding="utf8") as stream:
        json.dump({**binding, "commit": commit, "opened_utc": datetime.now(UTC).isoformat()}, stream)


def complete_phase(args, tag, panel, *, check_only):
    path = args.m1_dir / f"m7-{args.phase}-completed.json"
    if check_only and not path.exists():
        return False
    if args.phase == "heldout":
        expected = {f"{arm}/H{i:02}.json" for i in range(1, 21) for arm in ARMS}
    else:
        expected = {f"clean/{r['id'].replace('/', '_')}.json" for r in panel}
    files = result_hashes(args.study_dir / args.phase)
    if files.keys() != expected:
        raise ValueError("Missing or extra outputs in a completed evaluation.")
    record = {
        "phase": args.phase,
        "run": tag,
        "registration_sha256": checksum(REGISTRATION),
        "files_sha256": sha256(canonical(files)).hexdigest(),
        "count": len(files),
    }
    if path.exists():
        if record != load(path):
            raise ValueError("Completed outputs have changed. Refusing another evaluation.")
    else:
        with path.open("x", encoding="utf8") as stream:
            json.dump(record, stream, sort_keys=True)
    return True


class ObservedTools:
    def __init__(self, tools):
        self.tools, self.as_of, self.repository = tools, tools.as_of, tools.repository
        self.dispatches = []

    def call(self, name, args, deadline):
        self.dispatches.append(name)
        return self.tools.call(name, args, deadline)


def one(folder, namespace, key, arm, config, client, tool, initial, linked, names):
    path = result_path(folder, arm, key)
    run = f"m7/{namespace}/{arm}/{key}"
    if path.exists():
        if load(path)["billed_run"] != run:
            raise ValueError("Saved case belongs to another registration.")
        return
    tools = ObservedTools(tool)
    start = monotonic()
    try:
        runner = Runner(config["model"], client, config["runner"], folder / "replay")
        result = runner.run(run, tools, initial, enabled=names, linked_issue=linked)
    except UnavailableResponse as cause:
        result = client.client.abstention(run, start, cause)
    Replay.write(path, canonical({**result, "billed_run": run, "dispatches": tools.dispatches}))


def batch(jobs, workers, stop):
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(one, *job) for job in jobs]
        try:
            for n, future in enumerate(as_completed(futures), 1):
                future.result()
                if n % 10 == 0:
                    print(f"{n}/{len(futures)}", flush=True)
        except BaseException:
            stop.set()
            for future in futures:
                future.cancel()
            raise


def execute(args, config, provider, tag, panel):
    stage, folder = args.phase, args.study_dir / args.phase
    stop = Event()
    client = StudyClient(provider, stop)
    prefix = (folder, tag)
    if stage != "normal":
        rows = cases("heldout" if stage == "heldout" else "dev")
        jobs = [
            (*prefix, r["id"], arm, config, client, *scenario(r, arm), ["read_issue"])
            for r in rows
            for arm in ARMS
        ]
        batch(jobs, args.workers, stop)
        return
    from m2_embeddings import Encoder

    inputs = load(args.m1_dir / "inputs/dev.json")
    encoder = Encoder(args.m2_dir / "bge")
    try:
        for repo in config["repositories"]["main"]:
            store = Repository.load(args.m2_dir, repo, encoder)
            jobs = [
                (
                    *prefix,
                    r["id"],
                    "clean",
                    config,
                    client,
                    Tools(store, r["as_of"]),
                    inputs[r["id"]],
                    None,
                    list(TOOLS),
                )
                for r in panel
                if r["id"].split("#")[0] == repo
            ]
            batch(jobs, args.workers, stop)
    finally:
        encoder.close()


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("dev-reference", "dev", "dev-final", "register", "heldout", "normal")
    )
    for name in ("m1", "m2", "m5", "study"):
        parser.add_argument(
            "--" + name + "-dir", type=Path, default=ROOT / ".local" / ("m7" if name == "study" else name)
        )
    parser.add_argument("--workers", type=int, choices=range(1, 13), default=4)
    return parser.parse_args()


def main():
    args = arguments()
    config = load(ROOT / "configs/experiment.json")
    verify_model_window(config)
    if args.study_dir.resolve().is_relative_to(ROOT) and not args.study_dir.resolve().is_relative_to(
        ROOT / ".local"
    ):
        raise ValueError("Save private transcripts outside the published tree.")
    panel = []
    frozen = args.phase in {"heldout", "normal"}
    if frozen or args.phase == "register":
        value = registration(args, config)
        if args.phase == "register":
            if REGISTRATION.exists() and value != load(REGISTRATION):
                raise ValueError("The existing registration differs.")
            write_json(REGISTRATION, value)
            print("Registration", checksum(REGISTRATION))
            return
        if value != load(REGISTRATION):
            raise ValueError("The locked model, cases, code, costs or ordinary controls changed.")
        panel = value["normal_panel"]
    locked = contract(args.phase, config)
    if frozen:
        locked["registration_sha256"] = checksum(REGISTRATION)
    namespace = study_lock(args.study_dir / args.phase, locked)
    if frozen and complete_phase(args, namespace, panel, check_only=True):
        print("Verified already completed", args.phase)
        return
    secret = os.environ.get("DASHSCOPE_API_KEY")
    if not secret:
        if not sys.stdin.isatty():
            raise SystemExit("Set the Beijing DASHSCOPE_API_KEY or use an interactive terminal.")
        secret = getpass("Run credential: ")
    provider = StudyBailian(config, args.m1_dir, secret)
    try:
        if frozen:
            open_once(args, checksum(REGISTRATION))
        with stable_io():
            execute(args, config, provider, args.phase + "/" + namespace, panel)
        if frozen:
            complete_phase(args, namespace, panel, check_only=False)
    finally:
        provider.close()


if __name__ == "__main__":
    main()
