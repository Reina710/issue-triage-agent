"""Reconcile cached and uncached token charges for the completed Beijing pilot."""

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from statistics import median

from m1_probe import load
from m3_pilot import report


SNAPSHOT = "qwen3.7-flash-2026-07-15"
CACHE_FACTOR = Decimal("0.2")
SOURCE = "https://help.aliyun.com/zh/model-studio/context-cache"


def measured_cny(usage, model):
    if (model["region"], model["api_model"]) != ("cn-beijing", SNAPSHOT):
        raise ValueError("Check the implicit-cache price for this deployment.")
    prompt = usage["prompt_tokens"]
    output = usage["completion_tokens"]
    cached = usage["prompt_tokens_details"]["cached_tokens"]
    if type(cached) is not int or not 0 <= cached <= prompt:
        raise ValueError("Invalid implicit-cache token count.")
    tier = next(t for t in model["pricing_cny_per_million"]["tiers"] if prompt <= t["max_prompt_tokens"])
    input_rate = Decimal(str(tier["uncached_input"]))
    return (
        (prompt - cached + cached * CACHE_FACTOR) * input_rate + output * Decimal(str(tier["output"]))
    ) / 1_000_000


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m1-dir", type=Path, required=True)
    p.add_argument("--pilot-dir", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    lock = load(a.pilot_dir / "pilot-lock.json")
    ids = load(a.m1_dir / "manifests/dev_pilot.json")
    data = report(a.pilot_dir, a.m1_dir, ids, lock)
    costs = []
    with sqlite3.connect((a.m1_dir / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True) as db:
        for row in data["issues"]:
            run = lock["run_id"] + "/" + row["issue"]
            calls = db.execute("SELECT usage_json FROM agent_calls WHERE run=? AND state='done'", (run,))
            cost = sum(measured_cny(json.loads(item[0]), lock["contract"]["model"]) for item in calls)
            row["before_coupon_cny"] = float(cost)
            row["cost_cny_ceiling"] = row.pop("cost_cny")
            if cost > Decimal(str(row["cost_cny_ceiling"])) + Decimal("0.000000001"):
                raise ValueError("Measured cost is above its ledger ceiling.")
            costs.append(cost)
    data.update(
        implicit_cache_input_price_factor=float(CACHE_FACTOR),
        cache_price_source=SOURCE,
        total_before_coupon_cny=float(sum(costs)),
        mean_before_coupon_cny=round(float(sum(costs) / len(costs)), 9),
        median_before_coupon_cny=float(median(costs)),
        max_before_coupon_cny=float(max(costs)),
    )
    a.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in data.items() if k != "issues"}, indent=2))


if __name__ == "__main__":
    main()
