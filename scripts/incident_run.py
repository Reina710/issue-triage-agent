"""Run the blinded comparisons against the pinned provider with the existing cumulative ledger."""

import argparse
import os
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic

from incident_inputs import evaluation_digest, histories, samples
from incident_judge import challenger, ordering, prepare, request, verdict
from m1_github import write_json
from m1_probe import load
from m2_tools import canonical
from m3_bailian import input_bound
from m3_pilot import checksum
from m8_data import input_text
from m8_reference import case_path
from model_identity import verify_model_window
from study_engine import ROOT, study_lock
from study_transport import StudyBailian, UnavailableResponse

DEV = {"main", "confirmation", "remaining"}
EVALUATION = DEV | {"fresh", "new_audit", "earlier_test"}
COMPARISONS = "incident-judge/verdicts"


def contract(data):
    return study_lock(
        data / COMPARISONS,
        {
            "protocol": checksum(ROOT / "docs/incident-judge-method.md"),
            "judge": checksum(ROOT / "scripts/incident_judge.py"),
            "config": checksum(ROOT / "configs/experiment.json"),
            "provider": checksum(data / "m1/bailian-identity.json"),
            "route": checksum(ROOT / "configs/history-ranking.json"),
        },
    )


def comparison_tag(data, phases, cases):
    tag = contract(data)
    if phases != {"order_check"}:
        return tag
    return study_lock(
        data / "incident-judge/order-check",
        {
            "parent": tag,
            "order": checksum(ROOT / "scripts/incident_order.py"),
            "method": checksum(ROOT / "docs/incident-order-method.md"),
            "cases": evaluation_digest(cases),
        },
    )


def case_input(case, history):
    _, n = case["id"].split("#")
    when = case["when"]
    n = int(n)
    if history[n]["created"] != when:
        raise ValueError("Mismatched query date.")
    initial = case["initial"]
    if initial is None:
        row = history[n]
        if row["body_since"] != when:
            raise ValueError("The original query text is unavailable.")
        initial = input_text({"title": row["titles"][0][1], "body": row["body"]})
    ids = [p["issue"] for p in case["pairs"]]
    if len(ids) > 5 or len(set(ids)) != len(ids):
        raise ValueError("Invalid candidate set.")
    new, olds = prepare(history, n, when, initial, ids)
    stamp = sha256(canonical([case["id"], when, new, list(olds.items())])).hexdigest()
    return new, olds, stamp


def run_name(tag, key):
    return "incident-compare/" + tag + "/" + key


def perform(client, run, turn, payload, stop):
    if stop.is_set():
        raise RuntimeError("Study stopped.")
    # Previously interrupted responses are already charged once as unconfirmed.
    with closing(
        sqlite3.connect(f"file:{client.db_path.as_posix()}?mode=ro", uri=True)
    ) as db:
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='transport_costs'"
            ).fetchone()
            and db.execute(
                "SELECT 1 FROM transport_costs WHERE run=? AND turn=?", (run, turn)
            ).fetchone()
        ):
            return None
    try:
        return client.call(run, turn, payload, 35)
    except UnavailableResponse:
        return None


def compare(cfg, key, new, olds, ask, *, first_only=False):
    empty = {
        "valid": False,
        "issue": None,
        "grade": 0,
        "confidence": 0,
        "anchor": False,
        "other": None,
    }
    a = b = empty
    turns = []
    remaining = cfg["runner"]["token_budget"]
    first = ordering(key, 1, olds)
    for stage in (1,) if first_only else (1, 2):
        order = first if stage == 1 else challenger(key, olds, a)
        if not order:
            break
        payload = request(cfg["model"], new, olds, order, stage)
        bound = input_bound(payload) + payload["max_tokens"]
        if bound > remaining:
            break
        started = monotonic()
        answer = ask(stage, payload)
        turns.append(
            {
                "stage": stage,
                "order": order,
                "hash": sha256(canonical(payload)).hexdigest(),
                "reserve": bound,
                "elapsed": round(
                    answer["elapsed"] if answer else monotonic() - started, 3
                ),
                "tokens": answer["prompt_tokens"] + answer["completion_tokens"]
                if answer
                else 0,
                "unavailable": answer is None,
            }
        )
        if not answer:
            break
        if (
            answer["prompt_tokens"] > input_bound(payload)
            or answer["completion_tokens"] > payload["max_tokens"]
        ):
            raise ValueError("Provider usage outside reservation.")
        remaining -= turns[-1]["tokens"]
        choice = verdict(answer, new, olds, order, stage)
        if stage == 1:
            a = choice
        else:
            b = choice
    return {"a": a, "b": b, "turns": turns}


def comparison(cfg, client, key, new, olds, tag, stamp, dest, stop, first_only):
    def ask(stage, payload):
        return perform(client, run_name(tag, key), stage, payload, stop)

    result = compare(cfg, key, new, olds, ask, first_only=first_only)
    write_json(dest, {"id": key, "tag": tag, "inputs": stamp, **result})
    return result["a"]["valid"]


def run(data, phases, workers):
    cfg = load(ROOT / "configs/experiment.json")
    verify_model_window(cfg)
    if not all(
        (data / "m1" / k).is_file()
        for k in ("model-ledger.sqlite", "bailian-identity.json")
    ):
        raise ValueError("Existing shared ledger and model identity required.")
    key = os.environ["DASHSCOPE_API_KEY"]
    chosen = samples(data, phases)
    tag = comparison_tag(data, phases, chosen)
    if phases == EVALUATION:
        policy = load(ROOT / "configs/incident-judge-calibration.json")
        if policy["contract"] != tag or not policy["rule"]:
            raise ValueError("A matching, nonempty calibrated rule is required.")
        if policy["evaluation_inputs"] != evaluation_digest(chosen):
            raise ValueError(
                "Evaluation cohort or candidates differ from calibration lock."
            )
    stop = Event()
    completed = valid = 0
    with (
        closing(StudyBailian(cfg, data / "m1", key)) as client,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        pending = set()

        def finish_one():
            nonlocal completed, pending, valid
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                valid += int(f.result())
                completed += 1
                if completed == 20 and valid < 10:
                    raise ValueError(
                        "Most first passes failed validation. Check the provider format."
                    )
                if completed % 50 == 0:
                    print("Recorded", completed, "new cases", flush=True)

        try:
            for repo, history in histories(data):
                for k, c in sorted(chosen.items()):
                    if not k.startswith(repo + "#"):
                        continue
                    new, olds, stamp = case_input(c, history)
                    dest = case_path(data / COMPARISONS, c["phase"], k)
                    if dest.exists():
                        saved = load(dest)
                        if (k, tag, stamp) != (
                            saved["id"],
                            saved["tag"],
                            saved["inputs"],
                        ):
                            raise ValueError("Case lock differs.")
                        continue
                    if len(pending) >= workers:
                        finish_one()
                    pending.add(
                        pool.submit(
                            comparison,
                            cfg,
                            client,
                            k,
                            new,
                            olds,
                            tag,
                            stamp,
                            dest,
                            stop,
                            phases == {"order_check"},
                        )
                    )
            while pending:
                finish_one()
        except BaseException:
            stop.set()
            for f in pending:
                f.cancel()
            raise
    print("All comparison receipts complete", len(chosen), "new", completed, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["calibration", "evaluation", "order-check"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--workers", type=int, default=8, choices=range(1, 17))
    a = p.parse_args()
    if (
        a.phase == "evaluation"
        and not (ROOT / "configs/incident-judge-calibration.json").is_file()
    ):
        p.error("Freeze the calibration before scoring other cohorts.")
    phases = {
        "calibration": {"train"},
        "evaluation": EVALUATION,
        "order-check": {"order_check"},
    }
    run(a.data, phases[a.phase], a.workers)
