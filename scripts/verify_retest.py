"""Accept the corrected pilot only after checking its per-call budgets and evidence."""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

from m1_github import write_json
from m1_probe import load
from m3_agent import FINISH_VALIDATOR, check_finish, evidence_from


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--retest-dir", type=Path, required=True)
    p.add_argument("--first-billing", type=Path, required=True)
    p.add_argument("--billing", type=Path, required=True)
    a = p.parse_args()
    before, after = load(a.first_billing), load(a.billing)
    lock = load(a.retest_dir / "pilot-lock.json")
    config = lock["contract"]["runner"]
    if (
        after["run_id"] != lock["run_id"]
        or {r["issue"] for r in before["issues"]} != {r["issue"] for r in after["issues"]}
        or before["n"] != after["n"]
        or after["n"] != 30
        or after["snapshot"] != before["snapshot"]
    ):
        raise ValueError("Incomparable pilots.")
    reasons = Counter()
    repacked = 0
    checked = 0
    for item in after["issues"]:
        run = load(a.retest_dir / "results" / (item["issue"].replace("/", "_") + ".json"))
        if (
            not 0 < len(run["trace"]) <= config["max_steps"]
            or run["tokens"] > config["token_budget"]
            or run["elapsed_seconds"] > config["wall_seconds"]
            or run["trace"][-1]["decision"] != "finalized"
        ):
            raise ValueError("An issue failed the corrected pilot run bounds or finish rule.")
        refs = {}
        as_of = None
        for step in run["trace"]:
            if (
                step["prompt_tokens"] > step["input_bound"]
                or step["prompt_tokens"] + step["completion_tokens"] > step["tokens_remaining_before"]
            ):
                raise ValueError("An observed API call exceeded its input or cumulative allowance.")
            for tool in step["tools"]:
                if "result_sha256" not in tool:
                    continue
                digest = tool["result_sha256"]
                raw = (a.retest_dir / "replay/objects" / digest).read_bytes()
                if sha256(raw).hexdigest() != digest:
                    raise ValueError("Invalid evidence blob.")
                value = json.loads(raw)
                refs.update(evidence_from(value))
                as_of = value.get("as_of", as_of)
            repacked += step["repacked"]
            checked += 1
        terminal = run["trace"][-1]
        reasons[terminal["force_reason"] or "voluntary"] += 1
        # A result with no tool evidence may legitimately cite no earlier object.
        as_of = as_of or "2000-01-01T00:00:00Z"
        answer = {"as_of": as_of, **run["answer"]}
        if not FINISH_VALIDATOR.is_valid(answer) or check_finish(answer, refs, as_of)[2]:
            raise ValueError("An accepted answer contains an ungrounded reference.")
    passed = reasons["token_reserve"] < before["budget_exhausted"]
    result = {
        "passed": passed,
        "run_id": lock["run_id"],
        "n": after["n"],
        "verified_calls": checked,
        "finish_reasons": dict(reasons),
        "repacked_steps": repacked,
        "initial_token_forced": before["budget_exhausted"],
        "total_cny_ceiling": after["total_cny_ceiling"],
        "total_before_coupon_cny": after["total_before_coupon_cny"],
    }
    write_json(a.retest_dir / "acceptance.json", result)
    print(json.dumps(result, indent=2))
    if not passed:
        raise SystemExit("Premature token-based finalization did not decrease.")


if __name__ == "__main__":
    main()
