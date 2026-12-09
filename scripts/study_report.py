"""Common issue-level comparisons and metered fees for frozen experiments."""

import json
from collections import Counter
from functools import cache
from pathlib import Path
from random import Random
from statistics import mean, quantiles

from dev_metrics import interval, score
from delivery import bounded_evidence
from m1_probe import load
from m3_agent import conservative
from pilot_billing import measured_cny, unconfirmed


@cache
def deadline():
    return load(Path(__file__).resolve().parents[1] / "configs/experiment.json")["runner"]["wall_seconds"]


def at_deadline(result, seconds):
    answer, dropped = bounded_evidence(result["answer"])
    if dropped:
        result = {**result, "answer": answer, "optional_refs_trimmed": dropped}
    if result["elapsed_seconds"] is None:
        if result.get("case_status") != "transport_abstention" or result["answer"] != conservative():
            raise ValueError("Only an interrupted, conservatively scored case may lack timing.")
        return result
    if result["elapsed_seconds"] <= seconds:
        return result
    return {
        **result,
        "answer": conservative(),
        "budget_exhausted": True,
        "after_deadline": True,
        "case_status": result.get("case_status", "wall_abstention"),
    }


def read_result(folder, method, key):
    raw = load(folder / method / (key.replace("/", "_") + ".json"))
    return at_deadline(raw, deadline())


def bill(db, model, result):
    run = result["billed_run"]
    rows = db.execute(
        "SELECT state,usage_json,cny_ceiling FROM agent_calls WHERE run=? ORDER BY turn", (run,)
    ).fetchall()
    if (
        any(r[0] != "done" for r in rows)
        or len(rows) != result.get("rounds", len(result.get("trace", [])))
        or abs(sum(r[2] for r in rows) - result["cny_ceiling"]) > 1e-8
    ):
        raise ValueError("The metered ledger and saved experiment result differ.")
    return float(sum(measured_cny(json.loads(r[1]), model) for r in rows))


def metrics(folder, method, keys, rows, config, labels, db, human=None):
    pairs = [(key, rows[key], read_result(folder, method, key)) for key in keys]
    summary = score(pairs, labels, config["data"]["macro_f1_min_gold"], config["data"]["seed"], human)
    charges = [bill(db, config["model"], r) for _, _, r in pairs]
    summary["mean_before_coupon_cny"] = round(mean(charges), 9)
    summary["total_before_coupon_cny"] = round(sum(charges), 8)
    unknown = [unconfirmed(db, r["billed_run"]) for _, _, r in pairs]
    summary["unconfirmed_attempts"] = sum(x[0] for x in unknown)
    summary["unconfirmed_cny_ceiling"] = round(sum(x[1] for x in unknown), 9)
    summary["abstention_reasons"] = dict(
        Counter(r["case_status"] for _, _, r in pairs if r.get("case_status"))
    )
    summary["operational_abstentions"] = sum(summary["abstention_reasons"].values())
    summary["above_wall_clock"] = sum(bool(r.get("after_deadline")) for _, _, r in pairs)
    summary["optional_refs_trimmed"] = sum(r.get("optional_refs_trimmed", 0) for _, _, r in pairs)
    history_counts = [
        len(r["tools"])
        if "tools" in r
        else sum(a["name"] != "finish" for t in r["trace"] for a in t["tools"])
        for _, _, r in pairs
        if r.get("prior_tool_count_available", True)
    ]
    summary["history_tool_count_n"] = len(history_counts)
    summary["mean_history_tools"] = round(mean(history_counts), 3) if history_counts else None
    return summary


def label_table(methods):
    if not methods["Agent"]["n"]:
        return []
    names = list(methods)
    lines = [
        "| 类别 | gold 数 | 进入 macro-F1 | " + " | ".join(n + " F1" for n in names) + " |",
        "| --- | ---: | --- | " + " | ".join("---:" for _ in names) + " |",
    ]
    for label, ref in methods["Agent"]["label"]["classes"].items():
        values = [methods[n]["label"]["classes"][label]["f1"] for n in names]
        rendered = " | ".join("—" if v is None else f"{v:.3f}" for v in values)
        lines.append(f"| {label} | {ref['gold']} | {'是' if ref['in_macro'] else '否'} | {rendered} |")
    return lines


def task_hit(row, prediction, task):
    if task == "duplicate":
        if not row["duplicate_gold"]:
            return None
        return row["duplicate_gold"] in [x["issue"] for x in prediction["duplicates"][:5]]
    if not row["files_gold"]:
        return None
    return bool(set(row["files_gold"]) & {x["path"] for x in prediction["files"][:5]})


def paired(folder, keys, rows, method, reference, seed):
    by_task = {"duplicate": [], "files": []}
    for key in keys:
        a = read_result(folder, method, key)["answer"]
        b = read_result(folder, reference, key)["answer"]
        for task, values in by_task.items():
            first = task_hit(rows[key], a, task)
            if first is not None:
                values.append(int(first) - int(task_hit(rows[key], b, task)))
    return {
        task: {
            "n": len(v),
            "delta": round(mean(v), 6) if v else None,
            "paired_issue_bootstrap_95": interval(v, seed + ":" + task),
        }
        for task, v in by_task.items()
    }


def macro_lower(folder, keys, rows, eligible, seed):
    observed = [
        (rows[k]["label_gold"], read_result(folder, "Agent", k)["answer"]["label"])
        for k in keys
        if rows[k]["label_gold"]
    ]
    if not eligible:
        return None
    rng = Random(seed)
    estimates = []
    for _ in range(10_000):
        counts = Counter(rng.choices(observed, k=len(observed)))
        f1 = []
        for label in eligible:
            denominator = sum(c * ((g == label) + (p == label)) for (g, p), c in counts.items())
            f1.append(2 * counts[label, label] / denominator if denominator else 0)
        estimates.append(mean(f1))
    return round(quantiles(estimates, n=40, method="inclusive")[0], 6)
