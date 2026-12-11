# 自动判重的开发对照与独立复核

在原有 303 条开发工单上，成对判读把自动提示的正确目标从 **3/35 提到 7/35**，已知非重复工单上的误报从 **13/264 增到 16/264**。新增的 7 条提示有 4 条指对了维护者记录的目标。新的独立样本中，追加规则对 53 个有原生重复关闭记录的工单全部弃权。因此本次没有启用新的自动提示。当前版本通过人工复核入口能看到 24/35 个正确目标。 [预先约定的采用门槛](automatic-duplicate-method.md) · [逐项结果与 53 个关闭事件](automatic-duplicate-results.json)

| 样本 | 有明确目标的重复工单 | 自动命中，原版 → 试验版 | 可评分阴性上的误报，原版 → 试验版 |
| --- | ---: | ---: | ---: |
| 开发主组，189 条 | 16 | 1 → 2 | 11 → 12 / 169 |
| 开发复核组，114 条 | 19 | 2 → 5 | 2 → 4 / 95 |
| 其余开发工单，169 条 | 0 | 无阳性可评分 | 16 → 17 / 158 |
| 2024–2025 历史复核，211 条 | 47 | 追加规则命中 2 | 追加规则误报 1 / 164 |
| 新抽取的原生关闭记录和对照，173 条 | 53 | 追加规则命中 0 | 追加规则误报 0 / 120 |

前三行在同一份原 Agent 回执上比较，每行分母只包含有对应标准答案的工单。后两行只给判读器初始报告和当时可见的历史，没有收费 Agent 的搜索或阅读轨迹，单独衡量新增规则。新组与训练、此前的开发和历史面板按报告或已知重复目标排除了重合关系。所有 53 个正例都能追溯到带明确目标的 GitHub 关闭事件。分层抽样的重复率不能推算线上使用效果。 [抽样程序](../scripts/automatic_history.py) · [两组原有回执的指标](history-ranking.md)

## 53 个真实重复为什么全部漏掉

| 漏在哪一步 | 工单数 |
| --- | ---: |
| 正确目标未进检索前五 | 24 |
| 正确目标已进前五，判读器把另一条排在它前面 | 15 |
| 判读器首选正确，分数低于自动提示门槛 | 14 |

选对目标的最高分是 **0.85943**，原来只用 2023 年样本定出的门槛是 **0.97832**。有 **9 个已知非重复对照**的分数比这个最高分还高。这意味着即使事后知道答案，单独调低这一个门槛，在 120 个对照最多允许 3 个误报的条件下，仍然最多命中 **0/53**。另外，在 29 个进入前五的真实配对中，有 27 个在标题和症状两种文本输入上的问句模型分数都小于 0.1。最终判读分包含候选间分差，不能当作重复概率。 [失败阶段及回溯计算](automatic-duplicate-results.json)

Pydantic 的一对报告说明了漏报。两人都遇到 `model_dump(exclude_defaults=True)` 比较默认值失败，一人报告嵌套模型中的私有属性，一人报告 NumPy 字段。判读器挑中了维护者指向的目标，得分仍低于门槛。对照中还有一种更高分的情况。两张 Vite 工单都写到 `useDefineForClassFields: true`，一张要求只在热更新转译时使用该设置，一张报告类字段初始化顺序错误。这个对照没有查到维护者确认指往该目标的记录。只比对配置名和值会混淆这两类情况。 [Pydantic 新报告](https://github.com/pydantic/pydantic/issues/11680) · [维护者指向的旧报告](https://github.com/pydantic/pydantic/issues/7307) · [Vite 使用范围请求](https://github.com/vitejs/vite/issues/15477) · [Vite 初始化顺序问题](https://github.com/vitejs/vite/issues/11722)

## 拟合与误报复核

本轮先在 2022 年底前已关闭的 263 条独立工单上拟合，含 85 个明确重复。再用 2023 年的 141 条校准，含 59 个明确重复和 82 个阴性。每个候选从标题、症状、代码标识符和历史排序取证，两级模型按重复关系组交叉拟合。四种方案中，结合候选间差异的一种在校准集指对 6 个目标，在阴性上误报 1 次，并在 1 个阳性上指错目标。两种判读规则的参数在打开评测结果前已提交。新增百炼调用为零。 [校准参数](../configs/automatic-duplicate-calibration.json) · [参数冻结提交](https://github.com/Reina710/issue-triage-agent/commit/51c59fe) · [本地文本模型固定版本](https://huggingface.co/cross-encoder/quora-distilroberta-base/tree/f62e7a4b20b97195c2868e53ec59126df5eac743)

另行检验了能否把已有的薄弱自动提示转交人工。直接比较已有目标的两份原始报告，保留原来的三个正确目标，总计只少报了 **1 个**已知阴性，低于事先要求的 **3 个**。如果把真实旧目标交给这条规则检查，它还会把历史组的 4/47 个和新复核组的 1/53 个转回人工。两项试验都停留在离线评测。 [独立约定](duplicate-target-review-method.md) · [逐项核对](duplicate-target-review-results.json)

## 同期的文件定位检查

源码检索还有一个能稳定复现的遗漏。报告即使明确写出仓库文件路径，若该文件落在词面排名和历史提交排名各自的前八以外，原补选器可能跳过它。试验版能从当时的仓库树解析完整路径和 Windows 调用栈中的唯一路径，再经原来的源码行回读和交付校验。在全部 472 条开发工单上回放，三个面板的修复文件命中仍分别为 **34/61、22/33、18/44**，合计 **74/138**。这个遗漏确实存在，修正它这次没有多找回一张工单，因此文件补选也沿用现行规则。 [回归用例](../tests/test_explicit_source.py) · [472 条对照与路径工作量](explicit-source-results.json)

事后对照原文与当时的仓库树，在有修复标准答案的工单中有 38 条能解析出路径，其中 35 条点名了至少一个实际修复文件。8 条属于现有分诊遗漏的工单。报告人写明的路径可能排在第二个名额之后，这为单独检验“保留已有候选后，追加一条已读源码”提供了依据。 [路径覆盖与现行策略的对照](explicit-source-results.json)

## 复算

使用原私有数据目录时可运行下列命令复核两份报告。首次生成所需的固定权重、抽样、候选和特征分别由 `duplicate_pairs.py`、`automatic_history.py`、`duplicate_pair_study.py` 生成。正式时间留出、mypy 与时间探测题没有重新评分。

```sh
python scripts/automatic_study.py verify --data .local --policy configs/automatic-duplicate-calibration.json --report docs/automatic-duplicate-results.json
python scripts/duplicate_target_review.py verify --data .local --pair-policy configs/automatic-duplicate-calibration.json --policy configs/duplicate-target-review-calibration.json --report docs/duplicate-target-review-results.json
python scripts/repair_backfill_study.py verify --explicit-source --data .local --report docs/explicit-source-results.json
```
