# M0 候选仓库

采集时间为 2026 年 12 月 9 日 10:54（北京时间）。七个仓库均公开且未归档，关闭 Issue 超过 2,000 条，采集前一周均有推送。

| 仓库 | 主语言 | Stars | Issue 总数 | 已关闭 | 关闭 Issue 标签覆盖 | 重复标记 | 关联 PR 的关闭 Issue |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [pytest-dev/pytest](https://github.com/pytest-dev/pytest) | Python | 14,951 | 6,477 | 5,787 | 4,352（75.2%） | 44 | 1,084（18.7%） |
| [pydantic/pydantic](https://github.com/pydantic/pydantic) | Python | 29,928 | 5,856 | 5,288 | 4,814（91.0%） | 231 | 1,718（32.5%） |
| [python/mypy](https://github.com/python/mypy) | Python | 20,757 | 12,278 | 9,566 | 7,461（78.0%） | 124 | 2,504（26.2%） |
| [sphinx-doc/sphinx](https://github.com/sphinx-doc/sphinx) | Python | 8,117 | 7,588 | 6,537 | 5,896（90.2%） | 220 | 584（8.9%） |
| [vitejs/vite](https://github.com/vitejs/vite) | TypeScript | 84,553 | 8,975 | 8,471 | 7,733（91.3%） | 459 | 2,212（26.1%） |
| [vitest-dev/vitest](https://github.com/vitest-dev/vitest) | TypeScript | 17,728 | 4,621 | 4,223 | 3,142（74.4%） | 44 | 1,900（45.0%） |
| [vuejs/core](https://github.com/vuejs/core) | TypeScript | 55,310 | 6,228 | 5,681 | 2,052（36.1%） | 78 | 1,626（28.6%） |

## 选择建议

- **主仓库 pydantic/pydantic 与 vitejs/vite。** 两者关单标签覆盖率均超过 90%，共 690 条可检索的重复标记，覆盖 Python 和 TypeScript。Pydantic 依赖带 Rust 实现的核心，Vite 是多包工作区，历史依赖的兼容性须在确定样本窗口后核验。 [Pydantic 贡献指南](https://pydantic.dev/docs/validation/latest/get-started/contributing/) · [Vite 贡献指南](https://github.com/vitejs/vite/blob/main/CONTRIBUTING.md)
- **跨仓库留出 pytest-dev/pytest。** 它具备六类的明确标签、常规 Python 安装和测试路径，问题主要来自测试框架。44 条可检索重复标记覆盖全部历史，最终留出集实际重复样本数需按冻结后的时间窗核验。 [pytest 贡献指南](https://docs.pytest.org/en/stable/contributing.html)
- **其他候选。** Vitest 的显式 PR 关联比例最高，与 Vite 共用生态，适合作为 TypeScript 主仓库备选。Sphinx 的标签覆盖率高，PR 显式关联率仅 8.9%，文件定位评测的可用标注可能偏少。mypy 的关闭 Issue 量最大，抓取量更高。Vue 的标签覆盖率为 36.1%，人工审计和缺失标签的处理成本更高。

## 统计口径

- 总数为 GitHub Search API 的打开 Issue 与关闭 Issue 之和。所有查询都包含 `is:issue`。标签覆盖是关闭 Issue 中当前至少有一个标签的比例，关闭时的标签状态及有效类别覆盖率需要 M1 用时间线重建。
- 重复标记是原生关闭状态 `status:duplicate` 与各仓库明确的重复标签的去重并集。仅在评论中说明重复的 Issue 未计入，带标记的 Issue 也可能缺少可定位的目标。
- PR 关联比例使用 `linked:pr`，以关闭 Issue 为分母。该限定符使用 GitHub 能识别的关闭引用，M1 再核验合并状态、时间线及实际改动文件。
- [统计快照](m0-scouting.json) 保存每条查询、计数、采集时间和识别到的重复标签。采集脚本只请求聚合计数和标签定义。Search API 每条查询至多返回一项用于统计，脚本不保存这些 Issue 响应内容。 [GitHub 搜索限定符](https://docs.github.com/en/search-github/searching-on-github/searching-issues-and-pull-requests)

## 复核

M0 检查通过。Python 3.12 实跑了七个仓库的 GitHub API 统计，逐行核对了表格计数和比例。六类映射使用的源标签均存在于当次 GitHub 标签清单，文档相对链接和本地敏感目录的 Git 忽略规则已验证。

确认两个主仓库和一个跨仓库留出仓库、[标签映射草案](../configs/label_map/README.md) 和 `IA_BUDGET_CNY` 的金额。模型版本和对应发布日期随 M1 的时间切分一起确定。
