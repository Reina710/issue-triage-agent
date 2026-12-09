# M2 历史工具与检索验收

工具实例固定到一个仓库与一条 Issue 的创建时间。五个只读工具校验 JSON Schema，并返回结构化成功结果或错误码。每次查询默认限时 30 秒，响应最多 12,000 字节。Issue、评论、标签和分支事件与查询时刻相同时排除。工具收到的额外仓库、命令或时间覆盖参数会被拒绝。

## Dev 检索实测

以冻结的 472 条开发 Issue 为起点，其中 35 条有明确的更早重复目标。用每条的初始标题调用实际的 `search_issues`，只向该仓库严格更早的候选检索。35 个目标都在各自的历史索引中，前五名召回 13 个。

| 仓库 | 索引 Issue | 重复正例 | 前五命中 | Recall@5 | MRR@5 | 可验证分支快照 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Pydantic | 5,784 | 16 | 4 | 25.00% | 0.2083 | 154/157 |
| Vite | 8,883 | 19 | 9 | 47.37% | 0.3018 | 315/315 |
| 合计 | 14,667 | 35 | 13 | 37.14% | 0.2590 | 469/472 |

合计 Recall@5 的 95% Wilson 区间为 23.17%–53.66%，按 Issue 进行 10,000 次重抽样得到 22.86%–54.29%。前五名以外的倒数排名按零计，MRR@5 的重抽样区间为 0.1343–0.3933。Pydantic 有 3 条开发 Issue 的创建时刻落在分支事件链的缺口内，代码与文档工具会返回历史缺失。 [分仓结果与冻结指纹](m2-retrieval.json)

M1 与 M2 共 19 项测试通过，另有 4 个参数子例。两个真实仓库分别验证了旧版文件读取、符号查询和文档检索。测试还覆盖未来与同时刻的事件、历史正文编辑、评论脱敏、路径越界、符号链接、分支断链、工具参数和超时。

## 历史视图

- Issue 候选从仓库最早的记录开始枚举，覆盖所有在 2026-10-18 之前创建且采集时仍能通过 API 读取的公开 Issue，包括开放和关闭状态。第一遍只枚举 ID 与创建时间，第二遍按时间选择后读取详情。两仓使用同一采集规则，重复标准答案只在评分时使用。
- 标题按重命名事件还原，状态和原生标签按事件回放。只能读取在查询时已存在的正文版本。最近一次正文编辑晚于查询时刻时，正文记为缺失。评论最多取最初八条，再按创建及编辑时间过滤，可见文本中脱敏邮箱、用户提及和常见令牌格式。
- 代码和文档取 M1 记录的默认分支 `main`。GitHub 分支活动给出更新时间及变更前后的 SHA。选择严格早于查询时刻的最后一个事件。若下一个事件的变更前 SHA 与其不相接，返回历史缺失。冻结时刻之后的分支活动只用于核对链条连续性。文件内容从本地 Git 对象库读取，跳过符号链接、子模块、二进制和超过 512 KiB 的文件。结果包含 SHA、事件时间和引用行号。 [GitHub 分支活动接口](https://docs.github.com/en/rest/repos/repos#list-repository-activities)
- Issue 检索对可见标题计算 BM25，并与本地 BGE-M3 的余弦排名做 RRF 融合，常数为 60。向量采用固定版本的 8 位 ONNX BGE-M3、归一化 CLS 和最多 64 个 token，缓存键为文本哈希。文档的稀疏检索使用路径、标题和前 2,000 字符，向量使用路径和标题。代码检索使用 ripgrep 的固定字符串和 tree-sitter 的 Python、JavaScript、TypeScript 声明节点。 [BGE-M3](https://huggingface.co/BAAI/bge-m3) · [固定 ONNX 版本](https://huggingface.co/Xenova/bge-m3/tree/4de13258303883538bd53b696b452bf8099f0858)

## 运行

在 Python 3.12 环境安装项目依赖，并准备 Git、ripgrep 和 GitHub 只读凭据。以下命令使用已冻结的 M1 私有目录。两个镜像都只读取 Git 对象。

```bash
python -m pip install -r requirements.txt
python scripts/m2_embeddings.py --model-dir .local/m2/bge
git clone --bare --single-branch --no-tags --branch main https://github.com/pydantic/pydantic.git .local/m2/pydantic_pydantic.git
git clone --bare --single-branch --no-tags --branch main https://github.com/vitejs/vite.git .local/m2/vitejs_vite.git
python scripts/m2_collect.py --data-dir .local/m2 --m1-dir .local/m1 --repo pydantic/pydantic
python scripts/m2_collect.py --data-dir .local/m2 --m1-dir .local/m1 --repo vitejs/vite
python scripts/m2_benchmark.py --data-dir .local/m2 --m1-dir .local/m1
python -m pytest -q
```
