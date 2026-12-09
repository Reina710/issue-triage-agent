# Issue Triage Agent

一个面向公开 GitHub 仓库的 Issue 分诊研究项目。输入新 Issue 的标题和正文，目标是给出候选分类、疑似重复 Issue、相关源文件、待补信息和回复草稿，并为关键判断附上证据。

当前里程碑为 **M0（仓库与选型）**。仓库包含技术规范、候选仓库统计和标签映射草案。分诊 Agent、数据管线和 GitHub App 将在后续里程碑实现。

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

公开仓库只保留聚合统计、Issue 编号、派生标注和抓取脚本。后续数据集可以从 GitHub API 重建。Issue 正文、评论、原始 API 缓存、模型输出轨迹和凭据保存在本地忽略目录。

## 许可证

[MIT](LICENSE)
