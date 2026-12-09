# 统一标签映射草案

[draft.json](draft.json) 使用 GitHub API 返回的精确标签名，包含七个候选仓库。类别是 `bug`、`feature`、`question`、`docs`、`duplicate` 和 `invalid_or_wontfix`。空数组表示该仓库的当前标签表中没有足够明确的对应项。M1 会用关闭时的标签事件重建历史状态，旧标签别名经抽样核验再补充。

## 决策顺序

1. 最终关闭时有效的原生重复事件，或关闭时仍存在的明确重复标签，优先映射为 `duplicate`。重复目标另行记录，只有确认具体 Issue 编号才纳入重复检索的正例指标。解除重复标记的事件也参与重放。
2. 对其余 Issue，取关闭时刻有明确映射的全部标签。同时命中 `invalid_or_wontfix` 和单个主题类别时，草案保留关闭结论。其余多类别冲突进入人工复核。
3. 没有映射时保存 `label_gold = null`，并报告标注覆盖率。笼统的 GitHub `not_planned`、组件标签、优先级标签、`needs reproduction` 和 `need documentation` 进入证据记录，分类需要进一步核验。

待复核的弱信号包括 Vite 和 Vitest 的 `p3-minor-bug`，以及 Vue 的 `:hammer: p3-minor-bug`。这些标签字面上表示轻微 bug，草案先映射为 `bug`。M1 抽样确认它们的历史用法。Vue 的 `need documentation` 只表示待补文档，草案将 `docs` 保留为空。
