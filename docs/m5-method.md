# M5 开发集评测约定

修正版 30 条试跑通过后，在冻结的 472 条开发 Issue 上测 Agent、B0、B1、B2。若初始输入、工具语料、模型和运行器签名全部相同，对照中的 Agent 复用这 30 条修正版轨迹。所有对照按同一 Issue 的创建时间检索，基线规则见 [M4](m4-baselines.md)。

消融只用另划的 200 条 dev。四个变体分别移除代码检索、移除自检反馈、把轮数改为 4 或 12；证据条目始终由代码核对。标准模型的 8 轮结果取同一批 200 条作配对比较。M3b 固定夹具默认未加入模型工具集，因此本次实验无法估计移除该夹具的因果效果。

累计券前上限为 20 元。每次发起请求前按未命中缓存的最高可能费用预留，收到用量后按实际命中的输入 token 计算刊例费用。连接超时或网关中断时，保留这次预留的全额费用上界，把该样本计为系统回退并单列。服务端快照漂移会停止整批实验。修正版试跑与开发集运行器之间的两处改动仅把待对账费用加入预算累计数；复用检查校验两个版本的文件哈希，并比较计费函数以外的语法树。

重复检测以有更早目标的正例为分母。阴性分母取缺少重复证据且没有歧义标记的开发样本，正式留出阴性只用冻结的配对。文件指标只对有修复源文件的记录计分。每类至少 20 条 gold 才计入 macro-F1。人工标注可用时单独核验 `needs_info`，缺失时报告样本数。开发结果只用于确定预注册参数，正式留出仍需独立开启日志。

在项目根目录安装 `requirements.txt` 并设置北京地域的 `DASHSCOPE_API_KEY`。下列命令分别核对复测、运行开发集、验证全部轨迹及生成报告。各私有目录分别存放 M1 冻结数据、M2 历史索引和 M3 复测结果。

```bash
python scripts/verify_retest.py --retest-dir .local/m3-retest --first-billing docs/m3-pilot-costs.json --billing docs/m3-retest-costs.json
python scripts/m5_dev_study.py --m1-dir .local/m1 --m2-dir .local/m2 --retest-dir .local/m3-retest --study-dir .local/m5 --workers 8
python scripts/verify_study.py --study-dir .local/m5 --m1-dir .local/m1 --retest-dir .local/m3-retest --output docs/m5-verification.json
python scripts/m5_report.py --m1-dir .local/m1 --study-dir .local/m5
```

正式评测会核对版本库里已经提交的预注册文件、留出与评分记录哈希，再登记唯一一次开启。初始输入无法按时间复原时，所有方法一起排除该条并在报告内登记。设置只读 `GH_TOKEN` 后运行以下命令。

```bash
python scripts/final_eval.py --m1-dir .local/m1 --m2-dir .local/m2 --study-dir .local/m6
```
