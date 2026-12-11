# 加固后的文件定位与重复判断

在 Pydantic、Vite 的两组开发样本上，默认文件定位分别从 **15/61 提到 24/61**、从 **14/33 提到 19/33**。分诊 App 已采用文件补选。重复判断试过三种改法，均未达到事先写下的采用条件。默认自动判重仍使用加固 Agent 的原结果，分诊台现在会在疑似重复项旁显示历史链接、最高检索排名及是否读取过详情。 [默认交付结果](candidate-deployed.json) · [第二组与 App 输出核验](file-candidate-cap.json)

## 原来的 7/10 为什么掉到 3/10

逐条核对 M6 和 M8 已存的十条时间留出记录，三条两版都命中，三条两版都未命中，四条只有 M6 命中。核对范围包括最后一次模型实际提交的参数、工具对象的内容哈希、所属仓库及历史时刻。 [十条逐例记录](file-regression.json) · [核验脚本](../scripts/diagnose_file_regression.py)

| 只有 M6 命中的工单 | M8 轨迹中发生了什么 |
| --- | --- |
| Pydantic #14021 | 代码检索已经返回修复文件。模型因 token 预留进入强制收尾，提交的字段不符合格式，交付采用保守回退。 |
| Pydantic #14041 | 已看到修复文件。强制收尾时提交了合法的空文件列表。 |
| Vite #23905 | 已看到修复文件。正常收尾时也提交了空文件列表。 |
| Vite #23860 | 只搜索、读取历史 Issue，随后因 token 预留收尾，整条轨迹没有代码查询。 |

四条的加固版都没有记录到校验器删除文件。三条掉分发生在“已有正确证据 → 最终回答”之间，另一次发生在工具选择阶段。两版是独立的真实模型调用，归因限于可见的执行轨迹。本轮只读取这批封存记录，新增推理和评分全部在开发集。 [封存审计](file-regression.json)

## 文件改动与代价

当原答案通过完整校验且文件列表为空时，按源文件读取、定义匹配、检索排名和报告中的路径线索排列已验证候选。如果仍缺证据，用报告中的最多两个标识符查询当时的代码。最多补两个带行号的源文件。原 Agent 已列出的文件沿用原顺序。 [预设方法与采用条件](candidate-method.md)

| 配对指标 | 主组，189 条 | 复核组，114 条 |
| --- | ---: | ---: |
| 至少一个修复文件进前五 | 15/61 → **24/61** | 14/33 → **19/33** |
| 第一项就是修复文件 | 15/61 → **24/61** | 14/33 → **17/33** |
| 文件命中率增量，配对自助法 95% 区间 | +14.8 个百分点［+6.6，+24.6］ | +15.2 个百分点［+3.0，+27.3］ |
| 有文件 gold 的工单中，匹配修复记录的路径 / 所列路径 | 17/29 → 27/61 | 16/19 → 21/32 |
| 全组交付的路径条数 | 46 → 158 | 26 → 87 |

主组新增的 9 条都排第一，Pydantic 5 条、Vite 4 条。已知修复文件占返回路径的比例从 58.6% 降到 44.3%，维护者会看到更多待排查的文件。单独测试只补第一条时，主组保住所有命中，复核组却丢了两个正确文件，因此默认上限保留两条。两组的原有命中均保住。 [路径数与单候选对照](file-candidate-cap.json) · [单候选复核约定](file-candidate-cap-method.md)

- 主组中，Pydantic #13287 新增第一候选 `pydantic/experimental/pipeline.py`，Vite #21500 新增第一候选 `packages/vite/src/node/ssr/fetchModule.ts`，均在实际修复改动中。 [Pydantic 修复 PR](https://github.com/pydantic/pydantic/pull/13363/files) · [Vite 修复 PR](https://github.com/vitejs/vite/pull/22035/files)
- 复核组中，Pydantic #12813 的 `pydantic/main.py` 和 Vite #21984 的 `packages/vite/src/module-runner/utils.ts` 都排第二。 [Pydantic 修复 PR](https://github.com/pydantic/pydantic/pull/12816/files) · [Vite 修复 PR](https://github.com/vitejs/vite/pull/21985/files)

主组默认方案新增 126 次本地代码查询，模型调用两侧共享 1,106 次。平均耗时 **16.88 → 17.14 秒**，券前平均 **0.003023 元/条**，标签结果均为 60/91、macro-F1 为 0.487。在相同 189 条的另一份 M8 封存轨迹上，文件命中从 16/61 提到 22/61。两份轨迹来自相同工单，这项回放用于检查运行波动。 [默认方案成本与标签](candidate-deployed.json) · [旧轨迹回放](candidate-archive.json)

## 三种重复改动

每个格依次列出“正确目标进入前五”和“可评分阴性被标为疑似重复”。阳性要求维护者留下可核验的重复关系，阴性按原协议排除关系歧义和只有重复标签的样本。

| 自动判重方案 | 主组，16 个重复 / 169 个阴性 | 复核组，19 个重复 / 95 个阴性 |
| --- | --- | --- |
| 默认加固 Agent | **1/16，11/169** | **2/19，2/95** |
| 标题、标识符和检索排名打分 | 0/16，12/169 | 该面板所在的 282 条已用于选择词面阈值 |
| 逐项比较触发条件和症状，两边各需可核验引文 | 3/16，28/169 | 3/19，13/95 |
| 分类与重复建议冲突时转人工 | 1/16，5/169 | 1/19，2/95 |

词面打分丢了主组原有的正确目标。症状比较多找回了 2 条和 1 条，同时在两组分别新增 17 条、11 条阴性误报，超过事先设定的 3 个百分点上限。进入症状比较的候选池中，正确目标仅覆盖主组 5/16、复核组 8/19，扩大自动标记还受前端检索覆盖限制。把症状判断用作额外人工线索，主组在已有提示之外多找回 1 条，复核组新增 0 条。 [词面结果](candidate-fresh.json) · [症状比较约定](duplicate-symptom-method.md) · [判读器与人工队列结果](duplicate-symptom-results.json)

分类冲突转人工在主组少报了 6 条阴性，复核组损失 1 个原本正确的自动目标。旧 M5 的 472 条轨迹也从 6/35 降为 5/35。移动后的链接仍可见，但将正确结果移出自动候选会降低自动召回。产品保留原判，并给维护者展示每个现有候选的证据来源。两组交付的 21 个疑似重复链接均已核对，其中 20 个有成功读取旧 Issue 的记录。 [转人工约定](duplicate-handoff-method.md) · [四组复算](duplicate-handoff.json) · [界面输出核验](file-candidate-cap.json)

判读器还有一项输出限制。223 次调用中，133 次未通过输出格式或引文验证并沿用了原答案。其中 91 次模型给出弃权但附带字段不符合约定，41 次引文无法通过核验，1 次缺少或误填字段。 [两组判读状态统计](duplicate-symptom-results.json)

## 数据与复算

两组共 303 条互不重叠的开发 Issue，每条重新运行一次固定百炼模型 `qwen3.7-flash-2026-07-15`，再将同一份回答交给对照的两个版本。主组 189 条沿用 M8 开发分组。复核组 114 条从另外 282 条开发样本中取全部 19 个明确重复项及按固定哈希抽取的 95 条阴性。该组曾用于词面规则校准，也按重复状态富集，结果不代表线上流行率。各文件子集均低于 100 条，重复子集均低于 40 条。这些是开发集观察值，新的时间和跨仓库泛化效果仍待独立样本验证。 [开发集协议](candidate-method.md) · [分组与抽样实现](../scripts/symptom_panel.py)

303 次基础分诊共 **1,784 次模型调用、0.9219478 元**。症状实验另加 **223 次调用、0.0714366 元**。本轮合计 **0.9933844 元**，均为已确认券前费用，未确认请求为零。文件补选及分类冲突转人工均只用本地数据。 [主组回执](candidate-deployed.json) · [复核组与实验回执](duplicate-symptom-results.json)

下列命令在具备项目私有历史数据和本轮回执的工作区离线核验。路径示例使用 `.local`。原始工单正文、生成草稿和云端回执保存在私有数据目录。 [主组采集程序](../scripts/candidate_dev_runs.py) · [复核组采集程序](../scripts/symptom_panel.py)

```sh
python scripts/diagnose_file_regression.py --m1-dir .local/m1 --m6-dir .local/m6 --m8-dir .local/m8 --check docs/file-regression.json
python scripts/evaluate_candidates.py fresh --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --work-dir .local/candidate-quality --files-only --report docs/candidate-deployed.json --verify
python scripts/evaluate_file_cap.py --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --work-dir .local/candidate-quality --report docs/file-candidate-cap.json --verify
python scripts/symptom_study.py --m1-dir .local/m1 --m2-dir .local/m2 --m8-dir .local/m8 --work-dir .local/candidate-quality --report docs/duplicate-symptom-results.json --verify
python scripts/evaluate_duplicate_handoff.py --m1-dir .local/m1 --m2-dir .local/m2 --m5-dir .local/m5 --m8-dir .local/m8 --retest-dir .local/m3-retest --work-dir .local/candidate-quality --report docs/duplicate-handoff.json --verify
```
