# M8 本地级联评测约定

M8 将创建时的标题和正文交给本机的 Qwen2.5-1.5B-Instruct，输出六类概率。置信度达到开发集选定的阈值时，系统返回标签和历史重复候选。低于阈值、检索失败或预测为重复却找不到历史候选时，交给 M7 加固后的完整 Agent。文件定位、缺失信息判断和回复草稿由完整 Agent 提供。本地路径的五个检索结果均为待核查线索。

## 数据与训练

只读取 M1 的 dev 初始文本、dev 关单标签证据和 M5 的 dev 输出。准备程序先对照已发布的 M5 整批预测哈希。按仓库及历史标签分层，每层用固定种子排序，约 40% 留作校准，含缺少标签的样本。把规范化后全文完全相同或经已知重复目标相连的问题划为一组，排除训练侧与校准侧相连的记录。校准正文不参与梯度更新。

历史 gold 须有关闭时的标签依据。教师输出须在 120 秒内正常交付、最终结构有效、有非空引用，并且整条轨迹没有剔除无依据引用。每个教师引用均从私有工具对象重算 SHA-256，检查仓库、时间和对象归属。满足两种来源时，监督分布的 80% 给历史 gold，20% 给教师标签。仅有 gold 时使用独热监督。仅有合格教师时，训练权重为 0.4。全部样本只输入初始文本，标注和教师轨迹仅供构造训练目标。原文、教师输出及适配器保留在本机。 [开发数据构造](../scripts/m8_data.py)

基座固定为提交 `989aa7980e4cf806f80c7fef2b1adb7bc71aa306`，同时核对 safetensors 权重和分词器文件。训练限定本机 CUDA。冻结基座，以 LoRA 更新各层的查询、值投影，用模型原本绑定的词嵌入矩阵读取六个标签字母的 logits。六类 softmax 的最大值作为置信度。遮蔽填充，使用最后一个有效位置。上下文上限 192 token，优先保留标题和完整的数据边界。训练轮数、有效批量、损失、CUDA 软件版本、耗时及显存由训练脚本记录。 [官方基座](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/tree/989aa7980e4cf806f80c7fef2b1adb7bc71aa306) · [超参数](../configs/cascade.json)

原始 FP16 eager 实现在 GTX 1660 Ti 的第一层注意力输出出现非有限数值。单条及两条开发输入均重现，首次优化前停止。改用 PyTorch 的缩放点积注意力 SDPA 后，同样输入的六类得分与全部 LoRA 梯度均有限。基座仍以 FP16 存储，训练参数使用 FP32。优化器为 AdamW，恒定学习率，权重衰减 0.01。此次修正在校准打分和正式留出开启之前完成。

## 阈值与正式门槛

同一批校准问题分别实际运行本地模型、截止创建时间的历史检索，以及完整 Agent。三个策略共用同一条问题的已计费云端回执和同一份本地预测。直接分诊的云端模型费用记零，升级问题按该条实际回执计费。未确认费用沿用账本的上界。这里衡量百炼券前费用，本地电力、硬件折旧及一次性训练时间单列或注明未计。

阈值候选为 0.50 至 0.95 的固定网格及 0.99，另设全部升级。[配置](../configs/cascade.json) 给出确切取值。先保留开发集 macro-F1 比完整 Agent 最多低 0.02 的策略，再按云端费用节省比例的保守下界从高到低选择。并列时依次取更高的 macro-F1 和更严格的阈值。即使校准阶段达不到省费目标，也记录所选策略和全部网格结果。

正式目标是同一时间留出上标签 macro-F1 降幅不超过 0.02，且单条平均云端费用降低至少 50%。每类 gold 至少 20 条才计入 macro-F1。无合格类别时，报告逐类 F1、标签正确数及费用，质量门槛记为无法判定。除主指标外，再报告升级率、重复召回、阴性上的候选提示比例及已知修复文件命中。文件只在升级路径上可得。二元指标给 Wilson 及按 Issue 重抽样的 95% 区间，费用差和可计算的标签 F1 差采用配对重抽样。

M6 已公开此时间留出的总体结果。M8 先固定适配器、阈值、费用规则、代码和开发报告并提交，再记下二次使用原因，在原来的 `heldout_time` 上做一次配对评测。原 M6 日志及封存结果保持可核验。跨仓库的 mypy 和独立时间探测样本不用于本阶段。结果按既有样本量门槛解释。 [原时间留出规则](splits.md)

## 运行方法

研究环境使用项目原有的 `requirements.txt`，GPU 环境单独安装 `requirements-m8.txt`。本次 Windows 环境使用 Python 3.12 和 CUDA 12.1 版 PyTorch 2.5.1。先安装对应的 PyTorch wheel，再装 GPU 环境其余依赖。 [PyTorch 官方安装索引](https://pytorch.org/get-started/previous-versions/) · [隔离环境依赖](../requirements-m8.txt)

下面的 PowerShell 示例假定历史数据和私有产物位于项目的 `.local` 目录。`$gpu` 指向 GPU 环境中的 Python，普通 `python` 使用研究环境。下载时指定固定提交，离线训练和推理前均重新核验权重及分词器。云端对照复用原项目的百炼额度账本、快照检查和超时规则。

```powershell
$gpu = (Resolve-Path .local/m8-venv/Scripts/python.exe).Path
& $gpu -m pip install torch==2.5.1 --index-url https://download.pytorch.org/whl/cu121
& $gpu -m pip install -r requirements-m8.txt
& $gpu -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen2.5-1.5B-Instruct', revision='989aa7980e4cf806f80c7fef2b1adb7bc71aa306', local_dir='.local/m8/base', allow_patterns=['model.safetensors','config.json','tokenizer.json','tokenizer_config.json','vocab.json','merges.txt','LICENSE'])"
python scripts/m8_data.py --m1-dir .local/m1 --m5-dir .local/m5 --retest-dir .local/m3-retest --study-dir .local/m8
& $gpu scripts/m8_local.py train --base .local/m8/base --study-dir .local/m8
$history = @('--m1-dir','.local/m1','--m2-dir','.local/m2','--m5-dir','.local/m5','--m6-dir','.local/m6','--study-dir','.local/m8')
$evalArgs = @('--m1-dir','.local/m1','--m6-dir','.local/m6','--study-dir','.local/m8','--python',$gpu,'--base','.local/m8/base')
python scripts/m8_reference.py calibration @history
python scripts/m8_eval.py calibrate @evalArgs
```

新研究在独立的实验记录中提交预注册后，依次运行 `m8_eval.py open`、`m8_reference.py time` 和 `m8_eval.py evaluate`，分别使用上方对应的参数。对已完成的研究运行 `python scripts/m8_eval.py verify @evalArgs`，可从原记录离线复算阈值、引用、费用、全部路由和得分。

单条分诊入口接受含 `title`、`body` 的 UTF-8 JSON。调用方指定可信仓库和创建时间。本地路径返回分类及带引用的重复线索，升级路径返回完整分诊。 [单条入口](../scripts/m8_live.py)

```powershell
python scripts/m8_live.py --repo pydantic/pydantic --as-of 2026-09-01T00:00:00Z --input issue.json --python $gpu --base .local/m8/base --study-dir .local/m8 --m1-dir .local/m1 --m2-dir .local/m2
```
