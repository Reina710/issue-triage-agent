# M3 分诊循环与验收

运行器把仓库和 Issue 创建时间绑定到本次分诊。千问通过五个历史工具查找证据，用 `finish` 给出分类、置信度、候选重复、相关源文件、待补信息和回复草稿。Issue 与工具文本放在标明来源的数据字段中。核心工具在本地只读运行。

- 默认最多 8 轮模型调用，单条累计预算为 32,768 token，墙钟上限 120 秒。最后一轮留给 `finish`。输入尺寸预估、剩余 token 或时间触发上限时，运行器用现有证据收尾并记录 `budget_exhausted`。剩余额度连收尾调用都容纳不了时，输出需维护者复核的结果。
- 每个重复候选必须引用本条轨迹中对应的 Issue 编号，每个文件候选必须引用工具实际返回的同一源文件及行区间。无效引用、重复分类缺少对象、要求补充信息却没有说明缺什么，都进入代码自检。反馈纠正最多一次，最终剔除缺证据条目并计数。
- 每步记录工具选择、参数摘要、返回引用与内容哈希、token、耗时及费用。回放时核验工具结果的 SHA-256。模型请求按运行、轮次和请求哈希写入本地 SQLite，同一请求恢复时直接读已完成的结果。
- 百炼调用前预留刊例费用，M1 与后续模型调用共用 300 元账本。对账不确定或快照变化时中止。所有调用使用已固定的北京快照，成功响应才进入评测，券后现金金额以账号账单为准。 [百炼 Function Calling](https://help.aliyun.com/zh/model-studio/qwen-function-calling)

## 复算与试跑

M1 到 M3 共 26 项测试通过，另有 4 个参数子例。模拟模型覆盖跨对象引用、无效行号、自检重试、轮数与 token 耗尽、工具回放、重复请求计费和快照变化中止。

冻结的试跑清单包括 30 条 dev Issue，与 200 条消融清单互斥。试跑只读取初始输入、历史工具视图和试跑编号。开始时记录代码版本、配置、数据哈希及快照，恢复时逐项核对。每条完成后保存一份私有轨迹。离线汇总逐条核对 API 账本与轨迹，并输出每条费用、轮数、耗时及总额。

```bash
python -m pytest -q tests/test_m1.py tests/test_bailian_probe.py tests/test_m2_tools.py tests/test_m3_agent.py
python scripts/m3_pilot.py --m1-dir .local/m1 --m2-dir .local/m2 --pilot-dir .local/m3
python scripts/m3_pilot.py --m1-dir .local/m1 --m2-dir .local/m2 --pilot-dir .local/m3 --report-only
```
