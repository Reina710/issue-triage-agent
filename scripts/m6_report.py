"""Summarize the once-opened holdouts with paired comparisons, uncertainty, and trace evidence."""

from collections import Counter
import json
from random import Random
import sqlite3
from contextlib import closing
from statistics import quantiles

from dev_metrics import interval
from m1_github import write_json
from m1_probe import load
from m3_bailian import ledger_total
from pilot_billing import measured_cny
from study_engine import MAIN, ROOT
from study_report import bill, label_table, metrics, paired, read_result, task_hit


DOMAINS = {"heldout_time": "时间留出", "heldout_repo": "跨仓库留出"}
ENDPOINTS = {"duplicate": "重复 Recall@5", "files": "文件命中率@5"}
MODES = {
    "repeat": "重复调用同一工具及参数",
    "stop": "收尾时受限或缺少检索",
    "tool": "无效工具或参数",
    "retrieval": "返回的证据未覆盖目标",
    "removed": "代码删除了缺证据条目",
    "unused": "已有相关证据，最终未选入",
    "label": "分类分歧",
    "gold": "可独立确认的 gold 噪声",
    "transport": "推理连接中断",
    "unclear": "轨迹不足以判定",
}


def bounds(values):
    if not values:
        return None
    cuts = quantiles(values, n=40, method="inclusive") if len(values) > 1 else values * 40
    return [round(cuts[0], 6), round(cuts[-1], 6)]


def class_intervals(pairs, labels, supported, seed):
    rng = Random(seed)
    store = {label: {metric: [] for metric in ("precision", "recall", "f1")} for label in labels}
    macro = []
    if pairs:
        for _ in range(10_000):
            counts = Counter(rng.choices(pairs, k=len(pairs)))
            gold = Counter()
            predicted = Counter()
            for (reference, prediction), n in counts.items():
                gold[reference] += n
                predicted[prediction] += n
            f1s = []
            for label in labels:
                matches = counts[label, label]
                dest = store[label]
                if predicted[label]:
                    dest["precision"].append(matches / predicted[label])
                if gold[label]:
                    dest["recall"].append(matches / gold[label])
                denom = gold[label] + predicted[label]
                if denom:
                    dest["f1"].append(2 * matches / denom)
                if label in supported:
                    f1s.append(2 * matches / denom if denom else 0.0)
            if f1s:
                macro.append(sum(f1s) / len(f1s))
    return {
        "classes": {
            label: {metric: bounds(values) for metric, values in measures.items()}
            for label, measures in store.items()
        },
        "macro_f1": bounds(macro),
    }


def summarize(folder, keys, rows, method, config, labels, db):
    if not keys:
        return {"n": 0}
    summary = metrics(folder, method, keys, rows, config, labels, db)
    runs = [read_result(folder, method, key) for key in keys]
    seed = config["data"]["seed"] + ":formal:" + method
    label_pairs = [
        (rows[k]["label_gold"], r["answer"]["label"])
        for k, r in zip(keys, runs, strict=True)
        if rows[k]["label_gold"]
    ]
    supported = [k for k, v in summary["label"]["classes"].items() if v["in_macro"]]
    summary["label"]["issue_bootstrap_95"] = class_intervals(label_pairs, labels, supported, seed)
    observations = {
        "mean_before_coupon_cny": [bill(db, config["model"], r) for r in runs],
        "mean_cny_ceiling": [r["cny_ceiling"] for r in runs],
        "mean_seconds": [r["elapsed_seconds"] for r in runs if r["elapsed_seconds"] is not None],
        "mean_model_calls": [r.get("rounds", len(r.get("trace", []))) for r in runs],
        "mean_history_tools": [
            len(r["tools"])
            if "tools" in r
            else sum(a["name"] != "finish" for t in r["trace"] for a in t["tools"])
            for r in runs
            if r.get("prior_tool_count_available", True)
        ],
    }
    summary["mean_issue_bootstrap_95"] = {
        k: interval(values, seed + ":" + k) for k, values in observations.items()
    }
    return summary


def lost_tasks(row, a, b):
    lost = []
    if row["label_gold"] and a["label"] != row["label_gold"] == b["label"]:
        lost.append("label")
    for task in ENDPOINTS:
        if task_hit(row, a, task) is False and task_hit(row, b, task) is True:
            lost.append(task)
    target = row["duplicate_gold"]
    if target:
        ranks = [[x["issue"] for x in pred["duplicates"][:5]] for pred in (a, b)]
        if all(target in r for r in ranks) and ranks[0].index(target) > ranks[1].index(target):
            lost.append("duplicate_rank")
    elif not row["duplicate_ambiguous"] and a["duplicates"] and not b["duplicates"]:
        lost.append("matched_negative")
    return lost


def failure(key, row, agent, baseline):
    lost = lost_tasks(row, agent["answer"], baseline["answer"])
    if not lost:
        return None
    turns = agent["trace"]
    actions = [a for t in turns for a in t["tools"] if a["name"] != "finish"]
    seen = {r for a in actions for r in a.get("refs", [])}
    signatures = [a.get("args_sha256") for a in actions if a.get("args_sha256")]
    flags = []
    if len(signatures) != len(
        set((a["name"], a.get("args_sha256")) for a in actions if a.get("args_sha256"))
    ):
        flags.append("repeat")
    if agent.get("case_status") == "transport_abstention":
        flags.append("transport")
    if agent["budget_exhausted"] or not actions:
        flags.append("stop")
    if any(
        a.get("error") in {"invalid_arguments", "unknown_tool", "time_scope_mismatch"}
        or a["name"] == "unknown"
        for a in actions
    ):
        flags.append("tool")
    if agent["ungrounded"]:
        flags.append("removed")
    if "duplicate" in lost or "duplicate_rank" in lost:
        flags.append("unused" if f"issue#{row['duplicate_gold']}" in seen else "retrieval")
    if "files" in lost:
        flags.append(
            "unused" if any(ref.rsplit(":", 1)[0] in row["files_gold"] for ref in seen) else "retrieval"
        )
    if "label" in lost:
        flags.append("label")
    return {
        "issue": key,
        "lost_on": lost,
        "observations": list(dict.fromkeys(flags)) or ["unclear"],
        "trace": {
            "tools": [a["name"] for a in actions],
            "finish_reason": turns[-1].get("force_reason") if turns else None,
            "removed": agent["ungrounded"],
            "observed_refs": len(seen),
            "agent_label": agent["answer"]["label"],
            "b1_label": baseline["answer"]["label"],
            "label_gold": row["label_gold"],
        },
    }


def costs(db, model, cap):
    phases = {}
    for table in ("bailian_probes", "agent_calls"):
        values = db.execute(f"SELECT state,usage_json FROM {table}").fetchall()
        if any(state != "done" for state, _ in values):
            raise ValueError("Resolve unfinished calls before publishing the cumulative accounting.")
        phases[table] = {
            "confirmed_calls": len(values),
            "before_coupon_cny": round(
                float(sum(measured_cny(json.loads(raw), model) for _, raw in values)), 9
            ),
        }
    amount = sum(p["before_coupon_cny"] for p in phases.values())
    count, unknown = (0, 0.0)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='transport_costs'").fetchone():
        count, unknown = db.execute(
            "SELECT count(*),coalesce(sum(cny_ceiling),0) FROM transport_costs"
        ).fetchone()
    upper = ledger_total(db)
    if upper > cap + 1e-9 or amount + unknown > upper + 1e-8:
        raise ValueError("Cumulative costs exceed the registered ceiling.")
    return {
        "components": phases,
        "confirmed_before_coupon_cny": round(amount, 9),
        "unconfirmed_attempts": count,
        "unconfirmed_cny_ceiling": round(unknown, 9),
        "total_before_coupon_interval_cny": [round(amount, 9), round(amount + unknown, 9)],
        "uncached_reservation_upper_cny": round(upper, 9),
        "authorized_cap_cny": cap,
    }


def frontier(points):
    selected = []
    for point in sorted(set(points)):
        x, y = point
        if not any(a <= x and b >= y and (a < x or b > y) for a, b in points):
            selected.append(point)
    return selected


def chart(path, cohorts):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import PercentFormatter, MaxNLocator

    colors = ["#2563a0", "#c5651e", "#137465", "#744893"]
    markers = ["o", "s", "D", "^"]
    fig, axes = plt.subplots(2, 2, figsize=(9, 6.5), sharey=True, layout="constrained")
    for i, group in enumerate(DOMAINS):
        for j, endpoint in enumerate(("duplicate_recall_at_5", "file_hit_at_5")):
            ax = axes[i, j]
            points = []
            for index, method in enumerate(MAIN):
                result = cohorts[group]["methods"][method]
                if not result.get("n") or result[endpoint]["rate"] is None:
                    continue
                x, y = 1000 * result["mean_before_coupon_cny"], result[endpoint]["rate"]
                points.append((x, y))
                ax.scatter(
                    x,
                    y,
                    marker=markers[index],
                    s=65,
                    edgecolor=colors[index],
                    facecolor="none",
                    linewidth=1.7,
                    zorder=3,
                )
            best = frontier(points)
            if best:
                xs, ys = zip(*best)
                ax.plot(xs, ys, color="#56626d", linestyle="--", linewidth=1, zorder=1)
            ax.set_title(
                ("Time holdout" if i == 0 else "Cross-repo holdout")
                + "  /  "
                + ("Duplicate recall@5" if j == 0 else "File hit@5")
                + f"  (n={cohorts[group]['methods']['Agent'].get(endpoint, {}).get('n', 0)})",
                loc="left",
                fontsize=11,
            )
            ax.set_ylim(-0.075, 1.075)
            ax.set_xlim(left=-max([x for x, y in points] or [1]) * 0.08)
            ax.yaxis.set_major_formatter(PercentFormatter(1))
            ax.xaxis.set_major_locator(MaxNLocator(5))
            ax.grid(axis="y", alpha=0.22)
            ax.spines[["top", "right"]].set_visible(False)
            if i == 1:
                ax.set_xlabel("Confirmed CNY per 1,000 issues")
    handles = [
        Line2D([], [], linestyle="", marker=m, color=c, markerfacecolor="none", label=n)
        for n, c, m in zip(MAIN, colors, markers, strict=True)
    ]
    handles.append(Line2D([], [], color="#56626d", linestyle="--", label="Nondominated"))
    fig.legend(handles=handles, loc="outside lower center", ncol=5, frameon=False)
    fig.suptitle("Observed cost and quality on the registered holdouts", fontsize=15, fontweight="bold")
    fig.savefig(path, dpi=160)
    plt.close(fig)


def fmt(value, n=3):
    return "—" if value is None else f"{value:.{n}f}"


def rate(data):
    return "—" if not data["n"] else f"{data['hits']}/{data['n']}"


def write_markdown(path, data):
    lines = ["# 开源 Issue 分诊 Agent 留出评测", ""]
    dom = data["cohorts"]
    initial = []
    for group, name in DOMAINS.items():
        case = dom[group]
        a, b = (case["methods"][m] for m in ("Agent", "B1"))
        if a["n"]:
            initial.append(
                f"{name}中，Agent 和固定工作流 B1 的文件命中分别为 {rate(a['file_hit_at_5'])} 和 {rate(b['file_hit_at_5'])}，重复命中分别为 {rate(a['duplicate_recall_at_5'])} 和 {rate(b['duplicate_recall_at_5'])}"
            )
    lines += ["。".join(initial) + "。各子集可用数低于预注册门槛，结果仅作描述。", ""]
    lines += [
        "| 留出集 | 方法 | Issue | 标签 macro-F1 | 重复命中@5 | MRR@5 | 匹配阴性误报 | 文件命中@5 | 平均券前元 | 平均秒 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for g, name in DOMAINS.items():
        for meth, m in dom[g]["methods"].items():
            if m["n"]:
                lines.append(
                    f"| {name} | {meth} | {m['n']} | {fmt(m['label']['macro_f1'])} | {rate(m['duplicate_recall_at_5'])} | {fmt(m['mrr_at_5'])} | {rate(m['duplicate_false_positive_rate'])} | {rate(m['file_hit_at_5'])} | {m['mean_before_coupon_cny']:.6f} | {fmt(m['mean_seconds'], 2)} |"
                )
    lines += [
        "",
        "每类至少有 20 条 gold 才进入 macro-F1。破折号表示没有可计分的分母或符合门槛的类别。各类精确率、召回率、F1、支持数及区间在完整结果中单列。独立作者标注的进度见开发集报告，留出集的 `needs_info` 没有独立标注。 [完整指标与 95% 区间](m6-results.json)",
        "",
        "## Agent 相对 B1 的配对差值",
        "",
        "| 留出集 | 任务 | 有效 Issue | 命中率差 | 配对 95% 区间 | 平均费用倍数 |",
        "| --- | --- | ---: | ---: | --- | ---: |",
    ]
    for g, name in DOMAINS.items():
        for task, title in ENDPOINTS.items():
            item = dom[g]["agent_minus_b1"][task]
            ci = item["paired_issue_bootstrap_95"]
            ci_label = "—" if ci is None else f"[{fmt(ci[0])}, {fmt(ci[1])}]"
            lines.append(
                f"| {name} | {title} | {item['n']} | {fmt(item['delta'])} | {ci_label} | {fmt(dom[g]['agent_b1_cost_ratio'], 2)} |"
            )
    lines += [
        "",
        "费用按有回执的缓存 token 和北京刊例价计算。图中横坐标把单条平均费用换算为每千条的单位，虚线连接本次观测中成本与命中率均不被其他方法超越的点。",
        "",
        "![两个留出集四种方法的成本与命中率](m6-cost-quality.png)",
        "",
        "## 失败案例",
        "",
    ]
    failures = data["agent_worse_than_b1"]
    lines += [
        f"共有 {failures['eligible']} 条在至少一个适用目标上落后 B1，分析其中 {len(failures['examples'])} 条。同一条可能有多个可观察现象。分类分歧仅说明 Agent、B1 与维护者标签的关系。",
        "",
    ]
    for category, title in MODES.items():
        examples = [x for x in failures["examples"] if category in x["observations"]]
        if examples:
            lines += [f"**{title}（{len(examples)} 条）**", ""]
            for ex in examples[:2]:
                tr = ex["trace"]
                seq = " → ".join(tr["tools"]) or "无历史工具调用"
                lines.append(
                    f"- {ex['issue']} 的工具顺序为 {seq}。最终收尾原因 {tr['finish_reason'] or '自主结束或无末轮'}，已见引用 {tr['observed_refs']} 个，剔除 {tr['removed']} 项。Agent / B1 / gold 标签为 {tr['agent_label']} / {tr['b1_label']} / {tr['label_gold'] or '未计分'}。"
                )
            lines.append("")
    zeros = [v for k, v in MODES.items() if not any(k in ex["observations"] for ex in failures["examples"])]
    if zeros:
        lines += ["这些轨迹未提供足够证据判定以下现象：" + "、".join(zeros) + "。", ""]
    acc = data["cumulative_budget"]
    lines += ["## 逐类标签", ""]
    for group, name in DOMAINS.items():
        lines += [f"### {name}", "", *label_table(dom[group]["methods"]), ""]
    low, high = acc["total_before_coupon_interval_cny"]
    identity = data["observed_model_identity"]
    fingerprint_note = (
        "服务端未提供后端指纹，无法独立识别未改变快照标识的内部更新。"
        if not identity.get("fingerprint")
        else "各回执的服务端指纹均与登记值一致。"
    )
    lines += [
        "## 样本和费用核验",
        "",
        f"预注册后按同一开启记录处理 {sum(len(v) for v in data['included'].values())} 个独立 Issue。初始正文或标题无法按时间复原而排除 {len(data['attrition'])} 条。"
        f"全项目已确认券前用量金额 {low:.6f} 元，{acc['unconfirmed_attempts']} 次响应未确认，计入待对账上界后最多 {high:.6f} 元。累计授权上限 {acc['authorized_cap_cny']} 元。券后实付以账号账单为准。",
        "",
        f"所有纳入的百炼回执均通过固定快照 `{identity['snapshot']}` 的核对。" + fingerprint_note,
        "",
        "[开发集与消融](m5-dev.md) · [正式预注册](preregistration.json) · [开启记录](heldout_log.jsonl) · [逐项计分和失败案例](m6-results.json)",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf8", newline="\n")


def report(folder, m1, included, attrition, rows, prereg, verified):
    config = load(ROOT / "configs/experiment.json")
    labels = load(ROOT / "configs/label_map/selected.json")["labels"]
    mains = config["repositories"]["main"]
    cross = config["repositories"]["heldout_repo"]
    groups = {
        "heldout_time": [key for repo in mains for key in included[repo]],
        "heldout_repo": included[cross],
    }
    cohorts = {}
    runs = folder / "runs"
    with closing(
        sqlite3.connect((m1 / "model-ledger.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for name, keys in groups.items():
            methods = {m: summarize(runs, keys, rows, m, config, labels, db) for m in MAIN}
            paired_results = paired(runs, keys, rows, "Agent", "B1", config["data"]["seed"] + ":" + name)
            b1 = methods["B1"].get("mean_before_coupon_cny")
            ratio = methods["Agent"]["mean_before_coupon_cny"] / b1 if b1 else None
            cohorts[name] = {
                "methods": methods,
                "agent_minus_b1": paired_results,
                "agent_b1_cost_ratio": ratio,
                "descriptive_only": {
                    repo: prereg["descriptive_only"][repo]
                    for repo in (mains if name == "heldout_time" else [cross])
                },
            }
        accounting = costs(db, config["model"], prereg["budget_cny"])
    cases = [
        x
        for key in sorted(rows)
        if (x := failure(key, rows[key], read_result(runs, "Agent", key), read_result(runs, "B1", key)))
    ]
    if len(cases) > 30:
        chosen = Random(config["data"]["seed"] + ":failure").sample(cases, 30)
    else:
        chosen = cases
    data = {
        "cohorts": cohorts,
        "included": included,
        "attrition": attrition,
        "model": prereg["model"]["api_model"],
        "observed_model_identity": load(m1 / "bailian-identity.json"),
        "verification": verified,
        "agent_worse_than_b1": {"eligible": len(cases), "examples": chosen},
        "cumulative_budget": accounting,
        "uncertainty": "Binary outcomes include Wilson and paired-issue-unit percentile bootstrap intervals. Means and class rates use 10000 issue resamples; undefined resampled denominators are omitted for class rates.",
        "cross_label_threshold": prereg["cross_label"],
        "independent_holdout_needs_info_rows": 0,
    }
    docs = ROOT / "docs"
    write_json(docs / "m6-results.json", data)
    chart(docs / "m6-cost-quality.png", cohorts)
    write_markdown(docs / "report.md", data)
