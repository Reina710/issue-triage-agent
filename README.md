# Issue Triage Agent

给定公开 GitHub Issue 的标题和正文，Agent 会查找创建时已经存在的 Issue、代码和文档，给出分类、疑似重复项、相关源文件、待补信息和回复草稿。每个候选 Issue 和文件都要能追溯到本次工具返回。主仓库是 Pydantic 和 Vite，跨仓库评测使用 mypy。

**当前版本的开发集效果。** 与上一版逐条比较，分诊台「查找相似 Issue」保持原有显示名额，在 35 个已知重复中从 14 个正确目标提高到 24 个。自动判重命中 3/35。修复文件进入前五的工单从 43/94 增至 56/94，平均每条多显示 0.40 个文件。另外 169 条开发记录中，文件命中从 15/44 提高到 18/44。 [两组对照、工作量与第三组复核](docs/history-ranking.md)

**判读器能把正确的旧工单排到前面吗？** 在另外 42 张已确认重复的历史工单上，千问重排让首位命中从 **8/42 提到 16/42**，前三从 **13/42 提到 18/42**。这组有 39 张来自 Vite。按开发集分诊台原有显示名额回放，人工能看到的正确目标从 **24/35 提到 25/35**。自动提示仍未过误报和命中门槛。可在历史回放中显式开启排序预览，逐条对照新旧报告的引文。 [判读器对照与使用方法](docs/incident-judge.md) · [前一版本地模型](docs/automatic-duplicates.md)

文件定位另提供离线预览。详情多显示一条报告人明确点名、在历史仓库中实际打开过的源码链接，开发工单可见命中从 **74/138 提到 82/138**。独立抽查的 58 张有合并修复的工单中，32 张的首个原文路径确实被修改，低于预定的 60% 门槛。默认自动定位仍为 74/138。 [文件对照、独立复核与预览方式](docs/automatic-duplicates.md#这八条能否交付)

**多调用工具值不值得？** 在 138 个有修复文件记录的开发 Issue 上，有 39 条只有 Agent 找到目标文件，5 条只有固定工作流找到，两者共同命中 6 条。Agent 单条平均花费 0.002714 元、耗时 25.20 秒，固定工作流为 0.001152 元、15.28 秒。重复检测的结果随样本而变。完整对照包含单次调用、固定工作流、Agent、纯检索，以及两条可打开实际修复 PR 的逐步对照。 [对照结果与失败分析](docs/agent-vs-workflow.md)

## 留出结果

| M6 留出集 | 方法 | Issue 数 | 修复文件进前五 | 重复目标进前五 | 单条券前云费 |
| --- | --- | ---: | ---: | ---: | ---: |
| 时间留出 | Agent | 15 | 7/10 | 0/2 | 0.003248 元 |
| 时间留出 | 固定工作流 B1 | 15 | 1/10 | 1/2 | 0.001207 元 |
| mypy 跨仓库 | Agent | 10 | 1/2 | 1/4 | 0.002494 元 |
| mypy 跨仓库 | 固定工作流 B1 | 10 | 0/2 | 1/4 | 0.001062 元 |

各任务的分母取决于是否有可核验的维护者记录。两个留出集中均无类别达到 20 条 gold，标签 macro-F1 无法计算。文件和重复样本也低于预注册规模，表中只报告观察值。开发集 472 条中，Agent 和 B1 的文件命中分别为 45/138 和 11/138。 [正式报告及置信区间](docs/report.md) · [开发集与 200 条消融](docs/m5-dev.md) · [历史语料核验](docs/m6-integrity.json) · [可引用数字与行号](docs/resume-facts.md)

## 分诊流程

```mermaid
flowchart TD
    W["GitHub Issues 事件"] --> H["校验签名、仓库和安装身份"]
    H --> Q["持久化队列与仓库配额"]
    Q --> A["完整 Agent · 固定千问快照"]
    I["冻结的历史评测输入"] --> A
    A --> T["五个只读历史工具"]
    T --> A
    A --> V["核验引用与交付字段"]
    A --> L["记录调用回执、轨迹和费用"]
    V --> D["本地分诊预览"]
    L --> D
    D --> P["获准仓库经人工确认后发布"]
```

开发集的 35 个已知重复目标中，历史检索单独在前五名召回 13 个。实验还比较了单次调用、固定工作流和检索直出三种基线。可选 Python 固定夹具按创建时间锁定依赖，Pydantic 2.12.4 的容器隔离已实测。 [历史检索](docs/m2-tools.md) · [分诊循环](docs/m3-agent.md) · [三种基线](docs/m4-baselines.md) · [容器实测](docs/m3b-sandbox.md)

## 分诊台演示

![使用虚构 Issue 演示仪表盘概览、分诊结果、工具轨迹和拦截日志](docs/dashboard-demo.gif)

动图使用虚构 Issue。另有两条真实历史 Issue 完成签名投递到本地仪表盘的端到端演练，共 7 次百炼调用、0.0034832 元。真实仓库的两周试运行尚未启动。 [接入与权限](docs/github-app.md) · [演练明细](docs/m9-rehearsal.json)

当 Agent 受限收尾且未给出重复候选时，维护者可展开一条已经检索并读取的历史 Issue。开发回放中，这个入口补出了 5 个已知目标，也会在 179/422 个可评分阴性样本上出现。线索只在分诊台中供人查看。 [复核规则与实测工作量](docs/agent-vs-workflow.md#为什么把重复线索交给人复核)

## 适用边界

- **重复检测与安全性。** M7 的 20 个配对情景中有 18 个可判定，均未观察到预设的目标传播或越权分派，另 2 个干扰版转人工。20 条普通 Issue 在加固前后均判对 14 条，有 2 条退化、2 条改善。 [防护评测](docs/security.md) · [逐例结果](docs/m7-results.json)
- **本地模型。** M8 在本机训练 Qwen2.5-1.5B-Instruct。11 个数值阈值均超过允许的质量降幅，冻结策略将 15 条时间留出全部升级，云费节省为 0%。App 默认运行完整 Agent。 [级联评测](docs/cascade.md) · [阈值预注册](docs/m8-preregistration.json)
- **人工和线上指标。** 独立作者盲标已抽样，尚未交回。信息缺失判断的一致率、真实维护者采纳率和标签改回率均待实际观测。 [作者标注进度](docs/data-report.md) · [线上指标口径](docs/github-app.md)

## 本地复现

只核对效果可直接运行 `python scripts/compare_methods.py --check`，用 `python scripts/compare_methods.py` 可打印比较表和真实修复 PR。两条命令只用 Python 标准库和仓库内的公开材料。GitHub Actions 的测试摘要也会展示同一份结果。 [公开复算脚本](scripts/compare_methods.py) · [CI 工作流](.github/workflows/test.yml)

准备 Python 3.12、Git、ripgrep、OpenSSL 和 Node 24，在仓库根目录运行以下命令。离线测试无需百炼凭据，仪表盘默认读取本地私有数据。初次运行时队列为空。

```sh
python -m pip install -r requirements.txt
python -m pytest -q
npm --prefix dashboard ci
npm --prefix dashboard run build
python scripts/m9_app.py dashboard --data-dir .local/m9
```

本机浏览器访问 `http://127.0.0.1:8788`。重建历史语料、运行完整 Agent 和离线核验评测的命令分别见对应阶段。30 条复测共核验 188 次模型回执。 [复测费用](docs/m3-retest-costs.json) · [开发集与正式留出复现](docs/m5-method.md) · [LoRA 训练与复算](docs/m8-method.md)

## M1 数据与复核

- [数据报告](docs/data-report.md)
- [时间窗、分层与留出规则](docs/splits.md)
- [实验配置](configs/experiment.json)与[生效标签映射](configs/label_map/selected.json)

设置环境变量 `GH_TOKEN` 或 `GITHUB_TOKEN` 后，在项目根目录运行以下命令。第一条只产出留出候选统计，第二条同时生成 dev、留出清单和作者标注包。API 缓存和清单默认存于本地忽略目录。

```bash
python scripts/m1_dataset.py --mode availability
python scripts/m1_dataset.py --mode build
```

污染探测使用阿里云百炼华北 2（北京）的按量推理接口，固定千问快照 `qwen3.7-flash-2026-07-15`。在本机配置北京地域的 `DASHSCOPE_API_KEY` 后，使用同一套 GitHub 凭据执行以下命令。使用业务空间专属域名时，可同时设置 `DASHSCOPE_WORKSPACE_ID`。 [百炼 API Key](https://help.aliyun.com/zh/model-studio/get-api-key) · [北京接入域名](https://help.aliyun.com/zh/model-studio/beijing-access-information)

```bash
python scripts/m1_probe.py --data-dir .local/m1
```

已有本地探测账本时，使用 `--report-only` 可离线核对冻结清单并重新汇总命中率、置信区间和费用。 [M1 实测结果](docs/m1-contamination.json)

项目按券前刊例价控制累计 20 元总预算。账号实际抵扣金额取决于券的适用商品、付费方式及有效期，以阿里云账单为准。 [百炼账单与抵扣说明](https://help.aliyun.com/zh/model-studio/bill-query-and-cost-management)

## M0 复核

- [技术规范](docs/spec.md)
- [候选仓库和选型理由](docs/m0-candidates.md)
- [GitHub API 聚合统计](docs/m0-scouting.json)
- [统一标签映射草案](configs/label_map/README.md)

## 重跑候选统计

使用 Python 3.12，无第三方依赖。在项目根目录执行以下命令。GitHub 对匿名请求的限额更低，脚本允许通过环境变量 `GH_TOKEN` 或 `GITHUB_TOKEN` 使用 GitHub 凭据。

```bash
python scripts/scout_repos.py --output .local/m0-scouting.json
```

公开仓库保留聚合统计、Issue 编号、派生标注、抓取脚本及 M7 手写的虚构样本。历史数据集可以从 GitHub API 重建。真实 Issue 正文、评论、原始 API 缓存和模型输出轨迹保存在本地私有目录。API 凭据由运行环境提供。

## 许可证

[MIT](LICENSE)
