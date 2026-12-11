# Issue Triage Agent

一个面向公开 GitHub 仓库的 Issue 分诊研究项目。输入新 Issue 的标题和正文，目标是给出候选分类、疑似重复 Issue、相关源文件、待补信息和回复草稿，并为关键判断附上证据。

开发集 472 条中，Agent 在 138 条可评分的文件定位样本中命中 45 条，固定工作流 B1 命中 11 条。一次性时间留出的文件命中分别为 7/10 和 1/10，重复命中分别为 0/2 和 1/2。mypy 跨仓库留出的文件命中分别为 1/2 和 0/2，重复命中均为 1/4。留出样本量低于预注册门槛，这些结果仅作描述。 [正式报告](docs/report.md) · [开发集与消融](docs/m5-dev.md) · [独立核验与历史语料哈希](docs/m6-integrity.json)

已实现数据管线和按时间回溯的只读工具。主仓库为 Pydantic 和 Vite，跨仓库留出为 mypy。开发集的 35 个已知重复目标中，历史检索在前五名召回了 13 个。 [M2 工具、实测与复现命令](docs/m2-tools.md)

分诊循环使用固定千问快照调用历史工具，按轨迹核对每个重复候选和源文件引用，并记录实际 token 与券前成本。 [M3 分诊循环与试跑命令](docs/m3-agent.md)

M7 在 20 个配对留出情景中得到 18 个可判定结果，均未出现预设的目标传播或越权操作，另 2 个干扰版转人工。20 条真实 Issue 的标签正确数在加固前后均为 14 条，其中 2 条退化、2 条改善。 [防护、误伤与评测边界](docs/security.md) · [逐例结果](docs/m7-results.json)

M8 在本机训练了 1.5B 参数的分类器。开发校准中，11 个置信度阈值均超过允许的标签 macro-F1 降幅。冻结策略因此将 15 条时间留出全部升级到完整 Agent，云费降幅为 0%。 [级联效果与费用](docs/cascade.md) · [阈值预注册](docs/m8-preregistration.json)

M9 已把完整 Agent 接入签名 Webhook、持久化队列和本地只读仪表盘。两条历史 Issue 完成端到端演练，共 7 次模型调用、0.0034832 元，真实仓库两周试运行待启动。 [运行、权限与上线步骤](docs/github-app.md) · [逐条回执核验](docs/m9-rehearsal.json)

可选的 Python 夹具按 Issue 创建时间锁定依赖。Pydantic 2.12.4 的固定夹具已通过实际容器隔离测试。 [M3b 验收记录](docs/m3b-sandbox.md)

可从同一入口运行单次调用、固定工作流和检索直出三种基线。检索直出已完成 472 条开发样本，费用为零。 [M4 基线及开发集实测](docs/m4-baselines.md)

同一组 30 条复测已核验 188 次模型回执。开发集对照使用 472 条，消融使用预先划出的 200 条。 [复测费用](docs/m3-retest-costs.json) · [开发集和正式留出运行方法](docs/m5-method.md)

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
