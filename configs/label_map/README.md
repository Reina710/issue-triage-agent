# 统一标签映射

M1 使用 [selected.json](selected.json)。[draft.json](draft.json) 保留 M0 的七个候选仓库草案。

| 仓库 | M1 规则 |
| --- | --- |
| vitejs/vite | `p2-edge-case`、`p3-minor-bug` 和 `p5-urgent` 的说明明确指向 bug。`p2-to-be-discussed` 和 `p3-significant` 指向增强，归 `feature`。`p1-chore`、`p2-nice-to-have`、`p3-downstream-blocker` 和 `p4-important` 不提供单独的分类依据。尤其是 `p4-important` 同时覆盖行为不符和重要性能提升。 |
| python/mypy | `bug`、`crash`、`false-positive` → `bug`，`feature` → `feature`，`question` → `question`，`documentation` → `docs`。重复优先依赖原生时间线和可定位的维护者声明。`diagnostics`、`deferred`、主题标签和通用 `NOT_PLANNED` 保留为背景证据。 |
| pydantic/pydantic | 延用 M0 当前标签名映射。 |

对照 [Vite 标签接口](https://api.github.com/repos/vitejs/vite/labels?per_page=100) 和 [mypy 标签接口](https://api.github.com/repos/python/mypy/labels?per_page=100) 的标签名及说明核对。

映射使用 GitHub API 返回的精确标签名。类别是 `bug`、`feature`、`question`、`docs`、`duplicate` 和 `invalid_or_wontfix`。空数组表示当前标签表缺少明确对应项。

## 决策顺序

1. 有效的原生重复标记、维护者明确声明或关单标签 `duplicate` 优先。重复目标需核验为创建时间早于当前 Issue 的同仓库 Issue。解除重复标记的事件参与重放。
2. 其余 Issue 的明确 `invalid_or_wontfix` 标签优先于主题类。主题类集合在去重后只有一类时采用该类别，同时保留为重复匹配的底层主题类。
3. 多个主题类别冲突或无可映射标签时记录 `label_gold = null`，进入人工复核。组件、待补资料和含义不明确的优先级标签不单独触发分类。
