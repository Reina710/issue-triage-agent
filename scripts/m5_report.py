"""Reconcile dev measurements and write the preregistration before the first holdout opening."""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess

from m1_github import write_json
from m1_probe import load
from m3_pilot import checksum
from m5_dev_study import allowed_partitions
from study_engine import ABLATIONS, MAIN, ROOT, source_hashes
from study_report import label_table, macro_lower, metrics, paired, read_result, task_hit


def human_audit(path, m1):
    if path is None:
        return {}
    manifest = m1 / "manifests/dev_author_audit.json"
    if checksum(manifest) != load(ROOT / "docs/m1-sha256.json")["dev_author_audit"]:
        raise ValueError("Changed author audit partition.")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    result = {r["issue"]: r["needs_info"].strip().lower() for r in rows}
    if (
        len(rows) != 100
        or set(result) != set(load(manifest))
        or any(v not in {"yes", "no", "na"} for v in result.values())
    ):
        raise ValueError("The independent author audit is incomplete.")
    return result


def value(number, precision=3):
    return "—" if number is None else f"{number:.{precision}f}"


def repository_hits(folder, keys, rows, methods):
    output = {}
    for key in keys:
        repo = key.split("#")[0]
        domain = output.setdefault(repo, {})
        for method in methods:
            pred = read_result(folder, method, key)["answer"]
            totals = domain.setdefault(method, {"duplicate": [0, 0], "files": [0, 0]})
            for task, counts in totals.items():
                hit = task_hit(rows[key], pred, task)
                if hit is not None:
                    counts[0] += int(hit)
                    counts[1] += 1
    return output


def row_line(name, m):
    return (
        f"| {name} | {m['n']} | {value(m['label']['macro_f1'])} | {value(m['duplicate_recall_at_5']['rate'])} | "
        f"{value(m['mrr_at_5'])} | {value(m['duplicate_false_positive_rate']['rate'])} | "
        f"{value(m['file_hit_at_5']['rate'])} | {m['mean_before_coupon_cny']:.6f} | "
        f"{value(m['mean_seconds'], 2)} | {m['budget_exhausted']['hits']}/{m['n']} |"
    )


HEADER = [
    "| 方法 | 样本数 | macro-F1 | 重复 Recall@5 | MRR@5 | 重复误报率 | 文件命中率 | 平均券前元 | 平均秒 | 达到运行上限 |",
    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--m1-dir", type=Path, required=True)
    p.add_argument("--study-dir", type=Path, required=True)
    p.add_argument("--author-csv", type=Path)
    p.add_argument("--out-dir", type=Path, default=ROOT / "docs")
    a = p.parse_args()
    config = load(ROOT / "configs/experiment.json")
    parts = allowed_partitions(a.m1_dir)
    labels = load(ROOT / "configs/label_map/selected.json")["labels"]
    rows = {f"{r['repo']}#{r['number']}": r for r in load(a.m1_dir / "records/dev.json")}
    human = human_audit(a.author_csv, a.m1_dir)
    seed = config["data"]["seed"]
    contract = load(a.study_dir / "run-contract.json")
    verification = load(a.out_dir / "m5-verification.json")
    if (
        not verification["passed"]
        or verification["source_contract"] != contract["hash"]
        or verification["methods"]
        != ({m: len(parts["dev"]) for m in MAIN} | {m: len(parts["dev_ablation"]) for m in ABLATIONS})
    ):
        raise ValueError("The frozen dev and ablation runs have not passed their independent verification.")
    if contract["contract"]["sources"] != source_hashes() or contract["contract"]["model"] != config["model"]:
        raise ValueError("The scored methods differ from the frozen dev configuration.")
    with closing(
        sqlite3.connect((a.m1_dir / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        full = {
            method: metrics(a.study_dir, method, parts["dev"], rows, config, labels, db, human)
            for method in MAIN
        }
        variants = {
            method: metrics(a.study_dir, method, parts["dev_ablation"], rows, config, labels, db, human)
            for method in ("Agent", *ABLATIONS)
        }
    comparison = paired(a.study_dir, parts["dev"], rows, "Agent", "B1", seed + ":dev-paired")
    per_repo = repository_hits(a.study_dir, parts["dev"], rows, MAIN)
    ablation_pairs = {
        name: paired(a.study_dir, parts["dev_ablation"], rows, name, "Agent", seed + ":abl:" + name)
        for name in ABLATIONS
    }
    data = {
        "source_contract": contract["hash"],
        "full_dev": full,
        "agent_minus_b1": comparison,
        "per_repo_hits_and_denominators": per_repo,
        "ablation_200": variants,
        "ablation_minus_agent": ablation_pairs,
        "independent_author_rows": len(human),
        "verified_predictions_sha256": verification["predictions_sha256"],
        "host_io_history": [
            json.loads(line)
            for line in (a.study_dir / "io-history.jsonl").read_text(encoding="utf8").splitlines()
        ]
        if (a.study_dir / "io-history.jsonl").is_file()
        else [],
    }
    result = a.out_dir / "m5-dev-results.json"
    write_json(result, data)
    source_commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    eligible = [k for k, v in full["Agent"]["label"]["classes"].items() if v["in_macro"]]
    lower = macro_lower(a.study_dir, parts["dev"], rows, eligible, seed + ":macro-floor")
    macro = full["Agent"]["label"]["macro_f1"]
    eval_files = (
        "heldout_protocol.py",
        "final_eval.py",
        "m6_report.py",
        "study_report.py",
        "dev_metrics.py",
        "delivery.py",
        "verify_study.py",
        "m1_github.py",
        "github_transport.py",
        "pilot_billing.py",
        "study_io.py",
        "measured_study.py",
        "reconcile_study.py",
    )
    prereg = {
        "registered_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_commit": source_commit,
        "runner_and_retrieval_hashes": source_hashes(),
        "eval_code_sha256": {n: checksum(ROOT / "scripts" / n) for n in eval_files},
        "model": config["model"],
        "runner": config["runner"],
        "budget_cny": config["budget"]["IA_BUDGET_CNY"],
        "manifests": load(ROOT / "docs/m1-sha256.json"),
        "dev_result_sha256": checksum(result),
        "dev_verification_sha256": checksum(a.out_dir / "m5-verification.json"),
        "scoring_record_sha256": {
            repo: checksum(a.m1_dir / "records" / (repo.replace("/", "_") + ".json"))
            for repo in [*config["repositories"]["main"], config["repositories"]["heldout_repo"]]
        },
        "seed_history_sha256": {
            repo: contract["contract"]["inputs"][1 + 2 * i]
            for i, repo in enumerate(config["repositories"]["main"])
        },
        "label_map_sha256": checksum(ROOT / "configs/label_map/selected.json"),
        "severity": "Confirmatory only for subsets meeting frozen sample requirements. Other subsets are descriptive.",
        "minima": {
            k: config["data"][k]
            for k in (
                "label_min",
                "duplicate_min",
                "file_min",
                "macro_f1_min_gold",
                "heldout_repo_min_unique",
            )
        },
        "descriptive_only": {
            k: v["descriptive_only"]
            for k, v in load(ROOT / "docs/m1-availability.json")["repositories"].items()
        },
        "primary": {
            "reference": "B1",
            "method": "Agent",
            "endpoints": ["duplicate recall@5", "file top-5 hit rate"],
            "pass": "For each eligible endpoint, paired issue-bootstrap 95% lower bound > 0.",
            "pairing": "Same issue, 10000 resamples with replacement, percentile interval.",
        },
        "cross_label": {
            "dev_macro_f1": macro,
            "dev_lower_95": lower,
            "minimum_dev_ratio": round(lower / macro, 6) if macro else None,
            "minimum_gold_per_class": config["data"]["macro_f1_min_gold"],
        },
        "cost": "Report measured cache-adjusted pre-coupon CNY, uncached ceiling, and Agent/B1 cost ratio.",
        "failure_analysis": "Up to 30 Agent-worse-than-B1 cases on applicable labels, positive top-5 recall or rank, matched-negative false positives, or file hits. Report all if fewer, otherwise sample with the frozen seed.",
        "transport": "Unacknowledged calls keep their full fee ceiling and are never credited with a model response. During the formal and development studies they use the scored maintainer-review fallback. Include the operational abstention count.",
        "wall_time": "Across every method, only answers available within the registered wall_seconds are scored. A later result uses the same conservative review output, retains its actual elapsed time and fees, and is counted as an operational abstention.",
        "censored_timing": "If the worker process stopped before its elapsed time was saved, omit only that duration from means and intervals. Keep all charges and the conservative scored outcome.",
        "evidence_delivery": "If merging grounded references exceeds the final schema's 16-item limit, keep all candidate references first and fill remaining places from the original grounded references in order. Verify all raw references. Preserve all candidate predictions, labels and costs.",
        "attrition": "If an issue's initial title or body cannot be reconstructed at its frozen creation time, exclude it from all applicable methods and publish the reason.",
        "missing_human": "Report unavailable for needs_info agreement when independent audit is absent.",
        "corpus": "Only histories strictly earlier than each query. Reconstruct the evaluation-time corpus after logging the holdout opening. Reuse the two frozen dev history files with their hashes from the dev contract.",
        "reruns": "Keep the same execution and cached calls on interruption. Log the resume reason. Never replace a completed holdout measurement.",
    }
    path = a.out_dir / "preregistration.json"
    if path.exists():
        old = load(path)
        if {k: v for k, v in old.items() if k not in ("source_commit", "registered_at_utc")} != {
            k: v for k, v in prereg.items() if k not in ("source_commit", "registered_at_utc")
        }:
            raise ValueError("Existing preregistration differs. Preserve its history.")
    else:
        write_json(path, prereg)
    b1_price = full["B1"]["mean_before_coupon_cny"]
    relative_price = value(full["Agent"]["mean_before_coupon_cny"] / b1_price if b1_price else None, 2)
    lines = [
        "# M5 开发集结果",
        "",
        f"冻结开发集有 {len(parts['dev'])} 条。Agent 与固定工作流 B1 的重复命中分别为 "
        f"{full['Agent']['duplicate_recall_at_5']['hits']}/{full['Agent']['duplicate_recall_at_5']['n']} 和 "
        f"{full['B1']['duplicate_recall_at_5']['hits']}/{full['B1']['duplicate_recall_at_5']['n']}，文件命中分别为 "
        f"{full['Agent']['file_hit_at_5']['hits']}/{full['Agent']['file_hit_at_5']['n']} 和 "
        f"{full['B1']['file_hit_at_5']['hits']}/{full['B1']['file_hit_at_5']['n']}。"
        f"Agent 相对 B1 的平均券前费用倍数为 {relative_price}。",
        "",
        *HEADER,
        *[row_line(k, v) for k, v in full.items()],
        "",
        "## 分仓命中数",
        "",
        "| 开发仓库 | Agent 重复命中 | B1 重复命中 | Agent 文件命中 | B1 文件命中 |",
        "| --- | ---: | ---: | ---: | ---: |",
        *[
            "| "
            + repo
            + " | "
            + " | ".join(
                "/".join(map(str, domain[method][task]))
                for task in ("duplicate", "files")
                for method in ("Agent", "B1")
            )
            + " |"
            for repo, domain in per_repo.items()
        ],
        "",
        "## 逐类标签",
        "",
        *label_table(full),
        "",
        "## 200 条配对消融",
        "",
        *HEADER,
        *[row_line(k, v) for k, v in variants.items()],
        "",
        "重复误报率以可用阴性为分母，文件命中率以有已知修复源文件的样本为分母。运行上限包括 token、轮数与时间限制。单条费用已计入隐式缓存折扣，券后现金金额以账号账单为准。",
        "",
        f"共核验 {verification['counts']['predictions']} 份输出与 {verification['counts']['checked_tool_blobs']} 份工具返回。"
        f"{verification['counts']['outputs_with_optional_refs_trimmed']} 份结果合并引用后超出协议上限，交付时裁去 {verification['counts']['optional_refs_trimmed']} 个可选引用并保留所有候选证据。"
        f"另有 {verification['statuses'].get('transport_abstention', 0)} 份推理连接中断，另有 {verification['statuses'].get('wall_abstention', 0)} 份超过 120 秒才返回。这些输出均按转人工的默认答案计分，费用全部保留。{verification['counts']['uncaptured_wall_time']} 份中断样本缺失完整墙钟时间，耗时均值按有记录的样本计算。 [开发集核验](m5-verification.json)",
        "",
        f"作者独立审计纳入 {len(human)} 条。置信区间、逐类结果、证据剔除、工具轮数和配对差值见机器可读报告。 "
        "[完整结果](m5-dev-results.json) · [正式留出预注册](preregistration.json)",
        "",
    ]
    (a.out_dir / "m5-dev.md").write_text("\n".join(lines), encoding="utf8", newline="\n")
    print(
        f"Verified {len(parts['dev'])} full cases and {len(parts['dev_ablation'])} ablation cases per method."
    )


if __name__ == "__main__":
    main()
