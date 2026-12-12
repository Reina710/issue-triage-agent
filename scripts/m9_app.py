"""Run the private GitHub App dashboard, signed webhook receiver and persistent triage worker."""

import argparse
import json
import os
import sys
import time
from contextlib import closing
from getpass import getpass
from pathlib import Path
from threading import Thread

from incident_preview import preview_data
from m1_github import write_json
from m2_embeddings import Encoder
from m9_agent import execute, one
from m9_github import AppAPI, collect_reactions, preview, publish
from m9_queue import init, policy, transaction
from m9_server import server
from m9_similar import SimilarSearch
from study_engine import ROOT


def settings(path):
    data = json.loads(path.read_bytes())
    ids = [policy(data, r)["repository_id"] for r in data["repositories"]]
    if len(ids) != len(set(ids)):
        raise ValueError("A repository ID appears twice.")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=["serve", "dashboard", "worker", "once", "feedback", "preview", "publish"]
    )
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "configs/github-app.json")
    parser.add_argument("--ledger-dir", type=Path)
    parser.add_argument("--bge-dir", type=Path)
    parser.add_argument(
        "--frozen-m2", type=Path, help="Rehearse an archived development issue offline from GitHub."
    )
    parser.add_argument("--hook-port", type=int, default=8787)
    parser.add_argument("--preview-reported-source", action="store_true",
                        help="Show the experimental reporter-named source link in archived job details.")
    parser.add_argument("--preview-incident-order", action="store_true",
                        help="Replay verified comparisons in the archived similar-issue list.")
    parser.add_argument("--dashboard-port", type=int, default=8788)
    parser.add_argument("--job", type=int)
    a = parser.parse_args()
    if a.preview_reported_source and (a.mode != "dashboard" or not a.frozen_m2):
        parser.error("The reported-source preview requires dashboard mode and --frozen-m2.")
    if a.preview_incident_order and (a.mode != "dashboard" or not a.frozen_m2):
        parser.error("The incident preview requires dashboard mode and --frozen-m2.")
    d = a.data_dir.resolve()
    if d.is_relative_to(ROOT) and not d.is_relative_to(ROOT / ".local"):
        parser.error("Use a private data directory.")
    cfg = settings(a.config)
    path = d / "queue.sqlite"
    init(path)
    api = AppAPI()
    if a.mode == "dashboard":
        assets = ROOT / "dashboard/dist"
        if not all((assets / f).is_file() for f in ("index.html", "app.js", "style.css")):
            parser.error("Build the React dashboard first.")
        votes = preview_data(a.frozen_m2.resolve().parent) if a.preview_incident_order else None
        with (closing(SimilarSearch(d, bge=a.bge_dir, frozen=a.frozen_m2, incident_votes=votes)) as lookup,
              server("dashboard", a.dashboard_port, path, lambda: settings(a.config), b"", assets, similar=lookup,
                     preview_reported_source=a.preview_reported_source) as dash):
            dash.serve_forever()
        return
    if a.mode == "serve":
        secret = os.environ.get("IA_WEBHOOK_SECRET", "").encode()
        if len(secret) < 32 or a.hook_port == a.dashboard_port:
            parser.error("Set a random webhook secret of at least 32 bytes and distinct listener ports.")
        assets = ROOT / "dashboard/dist"
        if not all((assets / f).is_file() for f in ("index.html", "app.js", "style.css")):
            parser.error("Build the React dashboard first.")
        load_config = lambda: settings(a.config)
        with (
            closing(SimilarSearch(d, bge=a.bge_dir, frozen=a.frozen_m2)) as lookup,
            server("hook", a.hook_port, path, load_config, secret, assets) as hook,
            server("dashboard", a.dashboard_port, path, load_config, b"", assets, similar=lookup) as dash,
        ):
            t = Thread(target=hook.serve_forever, daemon=True)
            t.start()
            try:
                dash.serve_forever()
            finally:
                hook.shutdown()
                t.join()
        return
    if a.mode in {"preview", "publish"}:
        if not a.job:
            parser.error("Pass a job ID.")
        with transaction(path) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND state='done'", (a.job,)).fetchone()
            if not row:
                parser.error("A finished job is required.")
            value, digest = preview(row, policy(cfg, row["repo"]))
        print(json.dumps(value, ensure_ascii=True, indent=2))
        if a.mode == "preview":
            return
        if (
            not sys.stdin.isatty()
            or input(f"Approve this exact publication by entering APPROVE {digest[:12]}: ")
            != "APPROVE " + digest[:12]
        ):
            parser.error("Publication was not confirmed.")
        print(publish(path, lambda: settings(a.config), a.job, digest, api, time.time()))
        return
    if a.mode == "feedback":
        print("Synchronized comments", collect_reactions(path, cfg, api))
        return
    if not a.ledger_dir or not a.bge_dir:
        parser.error("Pass the shared model ledger and the pinned BGE directory.")
    secret = os.environ.get("DASHSCOPE_API_KEY")
    if not secret:
        if not sys.stdin.isatty():
            parser.error("Provide the Beijing credential in the worker environment.")
        secret = getpass("Run credential: ")
    encoder = Encoder(a.bge_dir)
    paths_file = d / "similar-sources.json"
    paths = json.loads(paths_file.read_bytes()) if paths_file.is_file() else {}
    paths["bge"] = str(a.bge_dir.resolve())
    if a.frozen_m2:
        paths["frozen"] = str(a.frozen_m2.resolve())
    write_json(paths_file, paths)

    def analyze(job, p):
        result = execute(path, d, a.ledger_dir, encoder, api, job, p, secret, a.frozen_m2)
        result["source"] = "historical_rehearsal" if a.frozen_m2 else "installation"
        return result

    last_feedback = 0
    try:
        while True:
            cfg = settings(a.config)
            job = one(path, cfg, analyze)
            if a.mode == "once":
                if job is None:
                    print("No eligible job.")
                    return
                with transaction(path) as db:
                    status = db.execute("SELECT state,reason FROM jobs WHERE id=?", (job,)).fetchone()
                print("Job", job, status["state"], status["reason"] or "")
                if status["state"] not in {"done", "superseded"}:
                    raise SystemExit(2)
                return
            if time.time() - last_feedback >= 300:
                try:
                    collect_reactions(path, cfg, api)
                except (OSError, ValueError, KeyError):
                    print("Feedback refresh deferred.", file=sys.stderr)
                last_feedback = time.time()
            if job is None:
                time.sleep(2)
    finally:
        encoder.close()


if __name__ == "__main__":
    main()
