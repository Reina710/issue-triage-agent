# 历史引用和修复记录的开发对照

本轮与前一版实际交付逐条比较。两组开发样本有 303 条，文件任务有 94 条带合并修复的工单，重复任务有 35 条带明确目标的工单。分诊台中可见的正确重复目标从 14 个增到 24 个，显示的链接总数相同。至少一个实际修复文件进入前五的工单从 43 个增到 56 个，平均每条开发 Issue 多显示 0.40 个文件。 [重复结果](history-duplicate-results.json) · [文件结果](history-file-backfill.json)

| 产品指标 | 主组，189 条 | 复核组，114 条 |
| --- | ---: | ---: |
| 相似 Issue 入口展开后看得到正确目标 | 6/16 → **10/16** | 8/19 → **14/19** |
| 单看检索结果前三名命中重复目标 | 5/16 → **9/16** | 6/19 → **11/19** |
| 全组展开入口需要查看的补充链接数 | 566 → 566 | 342 → 342 |
| 自动判重命中 | 1/16 | 2/19 |
| 至少一个修复文件进前五 | 24/61 → **34/61** | 19/33 → **22/33** |
| 首个文件就是已知修复文件 | 24/61 → **26/61** | 17/33 → **18/33** |
| 全组给出的文件条数 | 158 → 226 | 87 → 140 |
| 可评分工单中，实际修复路径 / 展示路径 | 27/61 → **37/86** | 21/32 → **25/46** |

## 重复检索

原来遗漏的 21 个目标中，13 个进了候选池却排在可见名额以外，8 个没有进池。这次从其他旧工单当时可见的重复指向、当前报告的同仓引用和近一年相似标题中补候选。用本地 MiniLM 比较两篇报告，再用早期开发数据学到的权重结合旧排序、目标当时是否仍开启、时间距离及历史引用排序。旧留言的作者权限在这个检索库里不可核验，界面把这类依据标为“更早的报告指向此 Issue”。早于新报告创建的工单才可入选，编辑晚于截止时刻的正文和评论不参与。 [评分前约定](history-ranking-method.md) · [模型固定版本](https://huggingface.co/Xenova/ms-marco-MiniLM-L-6-v2/commit/e746e4abf0750f080e1e996a20dfcb32482661f2)

两组开发集保住原有的 14 个正确目标，新增 10 个。两组共 29/35 个目标能进新候选池，其中 5 个仍排在最终可见名额外，另有 6 个未被检索到。Vite #23523 现在第一项就是维护者指向的 #8619。独立于拟合的 2024–2025 年历史样本中，同样三个候选，上一版命中 14/47，新版命中 **18/47**，逐例为新找到 7 个、移出 3 个。该历史组曾在上一轮评价，已知其基线。 [Vite 的公开讨论](https://github.com/vitejs/vite/issues/23523#issuecomment-5770576774) · [逐项变化](history-duplicate-results.json)

自动建议按 2023 年训练阴性分数取阈值。主组命中仍为 1/16，阴性误报从 11/169 升到 12/169。复核组命中 2/19 → 3/19，阴性误报均为 2/95。历史组命中 4/47、阴性误报 1/164。自动方案未达到两组各增加一个正确目标的门槛。产品只启用人工入口的新排序，每次最多补三条，与已有候选合计最多五条。训练使用 2023 年的 141 条，包含 59 个阳性。相对原有搜索，新排序在主组和复核组的每条额外耗时中位数分别为 0.75 秒、0.80 秒。 [生效配置](../configs/history-ranking.json) · [模型与分组](history-duplicate-results.json)

## 文件定位

首次试验用创建时默认分支的源码和从该提交向前最多一千条第一父链提交中的主题、变更路径重排。按原来上限交付，主组命中 36/61，复核组命中 22/33。如果逐条截到原来的实际输出长度，分别为 31/61 和 18/33，后者比原来少一个，所以没有采用直接重排。 [首轮结果](history-file-results.json)

实际生效的方案保留已有文件和顺序。原列表少于两项时，才把源码搜索与旧提交支持的候选补到空位，并重新读取当时版本的源码行、通过原有证据校验。Pydantic #12978 新增第二候选 `pydantic/mypy.py`，与随后合并的修复文件一致。把新列表逐条截到原长度，命中数回到原版的 24/61 和 19/33。新增的 13 次命中来自额外显示的文件。两个面板合计增加 121 条路径，在可评分工单中匹配已知修复的路径占比从 51.6% 降到 47.0%。 [Pydantic 合并修复](https://github.com/pydantic/pydantic/pull/13441/files) · [补位验收约定](repair-backfill-method.md)

另外在上述 303 条以外的全部 **169 条开发工单**上复核，44 条有修复文件。对每条复用同一份 M5 模型和工具回执，旧版与新版分别命中 **15/44、18/44**，旧命中全部保留。这个面板的路径数量为 94 → 151，在可评分工单中匹配已知修复的路径占比为 15/35 → 18/51。其中 11 份早期回执未通过当前收尾检查，两侧均保守收尾。该组未参与本轮文件方案选择。主组、复核组、另组的每条平均额外本地用时分别为 0.25、0.31、0.23 秒，来自共享同仓源码缓存的回放。 [完整开发复核](history-file-backfill.json)

## 复现与适用范围

两组重复检索和三个文件面板全部使用本地运算，本轮新增百炼调用为零。303 条重复检索通过分诊台实际使用的搜索服务逐项核对了 Issue 编号、顺序和链接，升级前的两份归档记录也通过了 HTTP 查询。472 条文件回放均检查前缀及新增源码链接。正式时间留出、mypy 和时间探测样本均未重新评分。两主组包含按重复状态抽取的样本，以上比例不能直接推算线上重复率或真实维护者的采纳率。 [分诊台复算](history-app-check.json) · [文件核验实现](../scripts/repair_backfill_study.py)

现有 M1、M2、M5、M8 以及上一轮开发回执和历史候选已放在同一私有工作目录时，可执行下列命令。分诊服务从 BGE 模型目录的同级目录 `issue-reranker` 读取固定权重。缺少该模型文件时使用上一版已验证的标题和正文排序。权重与分词器均在加载前验 SHA-256。

```sh
python scripts/pair_encoder.py --model-dir .local/m2/issue-reranker
python scripts/history_route_study.py collect --data .local
python scripts/history_route_study.py score --data .local --report .local/duplicates.json
python scripts/repair_history_study.py collect --data .local
python scripts/repair_history_study.py score --data .local --report .local/file-ranking.json
python scripts/repair_backfill_study.py collect --data .local
python scripts/repair_backfill_study.py score --data .local --report .local/file-backfill.json
python scripts/verify_similar_app.py --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --work-dir .local/similar-reports --quality-dir .local/candidate-quality --app-dir .local/m9 --depth-dir .local/retrieval-depth --report .local/app-check.json
python -m pytest -q tests/test_history_ranking.py
```
