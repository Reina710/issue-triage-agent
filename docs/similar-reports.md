# 查找相似 Issue

在分诊台打开一条记录，展开 **查找相似 Issue**，可比较最多三条更早的同仓报告。链接旁会标明标题检索、全文检索或共有代码标识符等依据。首次展开才运行本地查询。同一快照的近期结果会缓存。自动分诊、GitHub 回复和标签沿用原有规则。 [分诊台实现](../dashboard/src/main.tsx) · [生效配置](../configs/similar-reports.json)

## 从哪里找回重复目标

2026 年开发样本有 35 个维护者明确标出的重复目标。35 个目标当时均已存在于历史库，34 个有当时可用的正文。原 Agent 只在工具轨迹里找到 13 个，自动候选命中 3 个，计入原有人工线索后可看到 9 个。加入正文、报错文本、代码标识符和复现链接后，合并的候选池覆盖 27/35。这个池子包含标题前十、全文前二十五及原 Agent 查过的报告；最终展示名额另行计分。 [逐组统计](similar-reports-results.json)

检索先从当时的标题和正文取得候选，再用维护者确认过的重复关系学习排序。训练时，正确目标与同时搜到的靠前错误候选配对。历史标题改名、正文编辑和词频统计均按新 Issue 的创建时间过滤。关闭标签与维护者的结论只用于评分。 [检索实现](../scripts/similar_reports.py) · [成对排序](../scripts/similar_rank.py)

| 2026 年配对开发集 | 主组，189 条 | 复核组，114 条 |
| --- | ---: | ---: |
| 原有自动候选和人工线索能看到的正确目标 | 3/16 | 6/19 |
| 展开新入口后能看到的正确目标 | **6/16** | **8/19** |
| 已启用的自动判断命中 | 1/16 | 2/19 |
| 已启用的自动判断在可评分阴性上的误报 | 11/169 | 2/95 |
| 若每条都展开，额外展示的链接数 | 566，平均 2.99 条 | 342，平均 3.00 条 |

两组共增加 **5 个**维护者可见的正确目标。Vite #21893 的第一条补充链接就是维护者指向的 #21849。对照中的阴性工单也能搜到相似文本，若全部展开，两组阴性分别会看到 506 和 285 个额外链接。这个入口由人决定是否使用。实际维护者的使用率、采纳率和阅读耗时仍待线上观察。 [Vite 的公开讨论](https://github.com/vitejs/vite/issues/21893#issuecomment-4072374144) · [工作量与配对结果](similar-reports-results.json)

## 相同名额下的独立比较

从 Pydantic 与 Vite 的 2023–2025 年关闭记录中，核实了 119 个明确重复和 255 条对照。训练使用 2023 年底前已知结果且与后来评测关系组互斥的 141 条，其中 59 条为阳性。另取 2024–2025 年的 211 条独立复核，其中 47 条为阳性。分组及时间规则排除 22 条。两组 2026 开发 Issue 沿用已有的 303 条，正式留出集保持封存。历史样本按重复信号富集，不能用来估计线上重复率。 [公开数据的核验方式](../scripts/similar_history_sample.py) · [评分前冻结的规则](similar-reports-method.md)

| 同样返回前三条 | 2023 训练，59 个重复 | 2024–2025 独立复核，47 个重复 | 2026 主组，16 个重复 | 2026 复核组，19 个重复 |
| --- | ---: | ---: | ---: | ---: |
| 原有纯标题检索 | 14 | 6 | 4 | 7 |
| 标题、全文及已有检索记录固定加权 | 16 | 12 | 5 | 7 |
| 根据早期配对训练的排序 | **17** | **14** | **5** | **6** |

独立复核的前三命中从 12.8% 提到 29.8%。8 个目标只有新排序找到，原来找对的 6 个全部保留。2026 复核组单独比较前三时，新排序比纯标题少命中 1 个；合并产品中原有提示后，两者都能覆盖 8/19。报告列出全部 47 个历史阳性的公开 Issue、目标编号、GitHub 证据 ID 和两种排名。Pydantic #11399 与 Vite #15821 的正确目标分别排新列表第三和第二。 [逐项可复核结果](similar-reports-results.json) · [Pydantic 讨论](https://github.com/pydantic/pydantic/issues/11399#issuecomment-2636829830) · [Vite 讨论](https://github.com/vitejs/vite/issues/15821#issuecomment-1933644080)

## 自动判断与成本

自动追加尝试只使用由 2023 年对照确定的高分阈值。它在 2026 复核组把正确自动目标从 2/19 增到 4/19，阴性误报从 2/95 增到 3/95。主组仍为 1/16；独立历史复核中这条规则命中 0/47，并标记了 4/164 个阴性。按事先约定，产品只启用按需的人工入口。 [自动分支结果](similar-reports-results.json)

本轮没有新增百炼调用。开发两组索引就绪后的查询中位数分别为 0.67 秒和 0.61 秒。首次构建正文索引在本机约需 15–16 秒，首次打开还要加载本地嵌入模型。相似报告在本地仪表盘打开，云端主分诊无需等待。 [计时和样本数](similar-reports-results.json) · [本地搜索服务](../scripts/m9_similar.py)

## 复现

`similar_history_sample.py` 使用已有 GitHub 只读凭据，私有缓存保存完整关闭记录与原始文本。下列示例在仓库根目录执行；同一工作区需具有已冻结的 M1、M2、M8 数据与上一轮两组 Agent 回执。公共 CI 可直接从公开 JSON 核对等名额的命中数。

```sh
python scripts/similar_history_sample.py --m2-dir .local/m2 --work-dir .local/similar-reports
python scripts/similar_study.py collect --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --quality-dir .local/candidate-quality --work-dir .local/similar-reports
python scripts/similar_study.py score --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --quality-dir .local/candidate-quality --work-dir .local/similar-reports --report .local/similar-reports/recomputed.json
python -m pytest -q tests/test_similar_reports.py
```

新运行可对比报告中的排名、命中和误报。使用原始运行目录时，`similar_study.py verify` 还会核对计时与完整记录哈希。完整工作区可再运行 `verify_similar_app.py`，逐条通过 App 搜索服务比对 303 条预测，并对升级前已存的两条历史演练通过本地 HTTP 打开和重查。 [App 核验程序](../scripts/verify_similar_app.py) · [核验结果](similar-app-check.json)
