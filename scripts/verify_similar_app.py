"""Exercise the installed search service against all paired development predictions and the old local dashboard."""

import argparse
import json
import os
import shutil
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import ProxyHandler, build_opener

from history_routes import ranked
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_pilot import checksum
from m8_reference import case_path
from m9_agent import delivery
from m9_app import settings
from m9_server import server
from m9_similar import SimilarSearch, public_rows
from m9_verify import ro
from similar_rank import order, visible_candidates
from similar_study import members
from study_engine import ROOT
from study_report import at_deadline


def combined(a):
    _, inputs, gold, _, _ = members(a)
    policy = load(ROOT / "configs/similar-reports.json")
    report = load(ROOT / "docs/similar-reports-results.json")
    if (
        policy["on_demand"] != report["on_demand"]
        or policy["weights"] != report["model"]["weights"]
        or policy["automatic"] != report["automatic"]
        or policy["study_contract"] != report["contract"]
    ):
        raise ValueError("App policy differs from the evaluation decision.")
    counts = {
        p: {"issues": 0, "returned_links": 0, "visible_hits": 0}
        for p in ("main", "confirmation")
    }
    depth = getattr(a, "depth_dir", None)
    if depth:
        active = load(ROOT / "configs/history-ranking.json")
        study = load(ROOT / "docs/history-duplicate-results.json")
        if (
            active["study_contract"] != study["contract"]
            or active["weights"] != study["weights"]
            or not active["manual"]
            or active["automatic"]
        ):
            raise ValueError("Reranker policy differs from the evaluation decision.")
    with (
        TemporaryDirectory(dir=a.work_dir) as temp,
        closing(
            SimilarSearch(
                Path(temp),
                bge=a.m2_dir / "bge",
                frozen=a.m2_dir,
                historical=bool(depth),
            )
        ) as service,
    ):
        objects = Path(temp) / "replay/objects"
        objects.mkdir(parents=True)
        # Keep each repository warm while exercising the same code used by the HTTP route.
        for uid, k in enumerate(sorted(inputs), 1):
            group, when, target, _ = gold[k]
            owner, num = k.split("#")
            parent = a.quality_dir / ("fresh" if group == "main" else "confirmation")
            source = case_path(parent, "Agent", k)
            record = load(case_path(a.work_dir / "rankings", group, k))
            if record["prefix"] != checksum(source):
                raise ValueError("App case differs from ranked Agent prefix.")
            raw = at_deadline(load(source), 120)
            job = {
                "id": uid,
                "repo": owner,
                "issue": int(num),
                "created": when,
                "repo_id": 1,
                "content": sha256(canonical(inputs[k])).hexdigest(),
                **inputs[k],
            }
            result = {
                **delivery(raw, parent / "replay", job),
                "source": "historical_rehearsal",
            }
            for step in result["steps"]:
                for action in step["tools"]:
                    digest = action.get("result_sha256")
                    if not digest or (objects / digest).exists():
                        continue
                    original = parent / "replay/objects" / digest
                    try:
                        os.link(original, objects / digest)
                    except OSError:
                        shutil.copyfile(original, objects / digest)
            answer = service.query(job, result, [])
            if depth:
                saved = load(case_path(depth / "duplicates", group, k))
                if (
                    saved["baseline"]
                    != checksum(case_path(a.work_dir / "rankings", group, k))
                    or saved["contract"] != study["contract"]
                ):
                    raise ValueError("Enhanced case differs from the frozen ranks.")
                visible = visible_candidates(
                    record["auto"] + record["review"],
                    ranked(saved["rows"], active["weights"]),
                )
                if len(visible) != len(answer):
                    raise ValueError("Unexpected number of links for " + k)
                for expected, actual in zip(visible, answer, strict=True):
                    n = expected["issue"]
                    if (
                        actual["issue"] != n
                        or actual["url"] != f"https://github.com/{owner}/issues/{n}"
                        or actual["title"]
                        != service.history.view(n, when)["title"][
                            : len(actual["title"])
                        ]
                        or not actual["title"]
                        or any(
                            actual.get(flag) != expected[flag]
                            for flag in ("mentioned", "history_link", "semantic_scored")
                        )
                    ):
                        raise ValueError(
                            "App search differs from the paired ranking for " + k
                        )
            elif answer != public_rows(
                job,
                result,
                order(record["ranked"], policy["on_demand"], policy["weights"]),
            ):
                raise ValueError(
                    "App search differs from the baseline ranking for " + k
                )
            nums = record["auto"] + record["review"] + [v["issue"] for v in answer]
            counts[group]["issues"] += 1
            counts[group]["returned_links"] += len(answer)
            counts[group]["visible_hits"] += bool(target) and target in nums[:5]
            if uid % 100 == 0:
                print("Verified App cases", uid, flush=True)
    return counts


def old_dashboard(a):
    folder = a.app_dir
    config = folder / "config.json"
    dbfile = folder / "queue.sqlite"
    with ro(dbfile) as db:
        originals = {
            r[0]: r[1] for r in db.execute("SELECT id,result FROM jobs ORDER BY id")
        }
        fees = db.execute("SELECT count(*) FROM fees").fetchone()[0]
    browser = build_opener(ProxyHandler({}))
    results = []
    with (
        closing(SimilarSearch(folder, bge=a.m2_dir / "bge", frozen=a.m2_dir)) as lookup,
        server(
            "dashboard",
            0,
            dbfile,
            lambda: settings(config),
            b"",
            ROOT / "dashboard/dist",
            similar=lookup,
        ) as srv,
    ):
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            for i, blob in originals.items():
                if json.loads(blob).get("source") != "historical_rehearsal":
                    raise ValueError("Expected an archived local rehearsal.")
                url = f"http://127.0.0.1:{srv.server_port}/api/jobs/{i}"
                with browser.open(url, timeout=10) as res:
                    if not json.load(res)["can_search_similar"]:
                        raise ValueError(
                            "App did not expose the approved manual search."
                        )
                with browser.open(url + "/similar", timeout=120) as res:
                    ids = [v["issue"] for v in json.load(res)["candidates"]]
                with browser.open(url + "/similar", timeout=15) as res:
                    if ids != [v["issue"] for v in json.load(res)["candidates"]]:
                        raise ValueError(
                            "Opening the same query twice changed its answer."
                        )
                results.append({"job": i, "historical_candidates": len(ids)})
        finally:
            srv.shutdown()
            thread.join()
    with ro(dbfile) as db:
        if (
            originals != dict(db.execute("SELECT id,result FROM jobs"))
            or fees != db.execute("SELECT count(*) FROM fees").fetchone()[0]
        ):
            raise ValueError(
                "Read-only review changed a recorded answer or cloud charges."
            )
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for field in ("m1", "m2", "m8", "work", "quality", "app"):
        p.add_argument("--" + field + "-dir", required=True, type=Path)
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--depth-dir", type=Path)
    p.add_argument("--verify", action="store_true")
    a = p.parse_args()
    result = {"new_development": combined(a), "existing_dashboard": old_dashboard(a)}
    if a.verify:
        if load(a.report) != result:
            raise ValueError("App report differs.")
    else:
        write_json(a.report, result)
    print(result)
