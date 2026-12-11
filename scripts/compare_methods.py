"""Print or check the benchmark tables using only public, local artifacts and the standard library."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"
REPORT = DOCS / "agent-vs-workflow.md"
METHODS = {"B0": "单次调用 B0", "B1": "固定工作流 B1", "Agent": "Agent", "B2": "检索直出 B2"}


def artifact(name, digest=None):
    raw = (DOCS / name).read_bytes()
    if digest is not None and sha256(raw).hexdigest() != digest:
        raise ValueError(f"Changed published artifact: {name}")
    return json.loads(raw)


def label_counts(classes):
    # M5/M6 publish recall to six decimals. For these supports exactly one integer can match.
    correct = total = 0
    for row in classes.values():
        n = row["gold"]
        if not n:
            continue
        recall = row["recall"]
        hits = round(recall * n)
        if n >= 1_000_000 or not 0 <= hits <= n or round(hits / n, 6) != recall:
            raise ValueError("Published recall does not identify an exact label count.")
        correct += hits
        total += n
    return correct, total


def fraction(metric):
    return f"{metric['hits']}/{metric['n']}" if metric["n"] else "—"


def mean_with_n(value, count, total, places):
    if not count:
        return "—"
    suffix = "" if count == total else f"（n={count}）"
    return f"{value:.{places}f}{suffix}"


def file_examples(review):
    lines = ["", "### 两条可以查到修复 PR 的开发 Issue", ""]
    for bucket, winner in (("agent_only", "仅 Agent 命中"), ("b1_only", "仅固定工作流命中")):
        case = review["file_examples"][bucket]
        repo, issue = case["issue"].split("#")
        base = "https://github.com/" + repo
        prs = " · ".join(f"[修复 PR #{n}]({base}/pull/{n}/files)" for n in case["repair_prs"])
        gold = set(case["files_gold"])
        lines.append(f"**{winner}** · [{case['issue']}]({base}/issues/{issue}) · {prs}")
        lines.append("")
        for method in ("Agent", "B1"):
            run = case[method]
            actions = " → ".join(f"`{name}`" for name in run["history_tools"]) or "无历史工具调用"
            hits = [path for path in run["files"] if path in gold]
            if bool(hits) != (method == ("Agent" if bucket == "agent_only" else "B1")):
                raise ValueError("Example does not match its paired file outcome.")
            found = "命中 " + "、".join(f"`{path}`" for path in hits) if hits else "返回的文件列表未命中"
            lines.append(f"- {METHODS[method]} 调用模型 {run['model_calls']} 次，历史操作为 {actions}。{found}。")
        lines.append("")
    lines.append("两例分别取冻结开发清单中首次出现的两种结果。上表的配对计数涵盖全部有文件参考答案的样本。")
    return lines


def review_table(review):
    groups = review["review"]["groups"]
    recovered = review["review"]["additional_known_targets"]
    if sum(row["n"] for row in groups.values()) != review["issues"]:
        raise ValueError("Development review groups do not cover the full manifest.")
    if (len({r["issue"] for r in recovered}) != len(recovered)
            or len(recovered) > groups["target_known"]["offered"]):
        raise ValueError("Unexpected repeated or excess review hits.")
    lines = [
        "| 开发集回放 | Issue 数 | 有可展开的线索 | 线索等于维护者记录的重复目标 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for group, title in (
        ("target_known", "有已知重复目标"),
        ("scorable_negative", "按 M5 规则可作阴性"),
        ("target_unknown", "重复关系待定"),
    ):
        row = groups[group]
        if not 0 <= row["offered"] <= row["n"]:
            raise ValueError("Invalid review coverage.")
        matched = str(len(recovered)) if group == "target_known" else "—"
        lines.append(f"| {title} | {row['n']} | {row['offered']} | {matched} |")
    offered = sum(r["offered"] for r in groups.values())
    lines += ["", f"{review['issues']} 条开发 Issue 中有 {offered} 条满足展示条件，共补出 {len(recovered)} 个自动输出漏掉的已知目标。"]
    return "\n".join(lines)


def render():
    prereg = artifact("preregistration.json")
    m5 = artifact("m5-dev-results.json", prereg["dev_result_sha256"])
    integrity = artifact("m6-integrity.json")
    m6 = artifact("m6-results.json", integrity["results_sha256"])
    review = artifact("dev-review.json")
    if (
        review["m5_predictions_sha256"] != m5["verified_predictions_sha256"]
        or review["manifest_sha256"] != artifact("m1-sha256.json")["dev"]
    ):
        raise ValueError("Development review and published comparison describe different runs.")
    groups = {
        "开发集": m5["full_dev"],
        "时间留出": m6["cohorts"]["heldout_time"]["methods"],
        "mypy 留出": m6["cohorts"]["heldout_repo"]["methods"],
    }
    lines = [
        "| 样本 | 方法 | 标签正确数 | 重复命中@5 | 文件命中@5 | 单条云费（元） | 单条耗时（秒） | 模型调用/条 | 历史工具调用/条 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for partition, methods in groups.items():
        for method, title in METHODS.items():
            m = methods[method]
            correct, total = label_counts(m["label"]["classes"])
            duration = mean_with_n(m["mean_seconds"], m["observed_time_n"], m["n"], 2)
            history = mean_with_n(m["mean_history_tools"], m["history_tool_count_n"], m["n"], 2)
            lines.append(
                f"| {partition}（{m['n']}） | {title} | {correct}/{total} | {fraction(m['duplicate_recall_at_5'])} | "
                f"{fraction(m['file_hit_at_5'])} | {m['mean_before_coupon_cny']:.6f} | {duration} | "
                f"{m['mean_model_calls']:.3f} | {history} |"
            )
    lines += [
        "",
        "| 同一开发 Issue 上比较 | 两者都对 | 仅 Agent 对 | 仅工作流对 | 两者都错 | 有 gold 的 Issue |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    dev = groups["开发集"]
    for key, name, field in (
        ("label", "标签分类", None),
        ("duplicate", "重复目标进前五", "duplicate_recall_at_5"),
        ("files", "修复文件进前五", "file_hit_at_5"),
    ):
        counts = review["paired"][key]
        both, agent, baseline, neither = (counts.get(k, 0) for k in ("both", "agent_only", "b1_only", "neither"))
        count = both + agent + baseline + neither
        for method, hits in (("Agent", both + agent), ("B1", both + baseline)):
            m = dev[method]
            expected = (m[field]["hits"], m[field]["n"]) if field else label_counts(m["label"]["classes"])
            if (hits, count) != expected:
                raise ValueError(f"Paired {key} counts disagree with the original {method} summary.")
        lines.append(f"| {name} | {both} | {agent} | {baseline} | {neither} | {count} |")
    lines += file_examples(review)
    return {"comparison": "\n".join(lines), "review": review_table(review)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--update", action="store_true")
    args = parser.parse_args()
    sections = render()
    if not (args.check or args.update):
        print("\n\n".join(sections.values()))
        return
    content = REPORT.read_text(encoding="utf-8")
    updated = content
    for name, table in sections.items():
        start, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
        before, body = updated.split(start)
        _, after = body.split(end)
        updated = before + start + "\n\n" + table + "\n\n" + end + after
    if args.update:
        REPORT.write_text(updated, encoding="utf-8", newline="\n")
    elif content != updated:
        raise SystemExit("Published comparison tables differ. Inspect the archives before updating.")
    else:
        print("Verified four methods, three cohorts and paired development outcomes.")


if __name__ == "__main__":
    main()
