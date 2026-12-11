# M9 GitHub App 与试运行

本地端到端演练已完成。两个历史开发样本从签名 Webhook 进入持久队列，经完整 Agent 生成分诊预览。7 次百炼调用共 0.0034832 元。演练没有安装在 Pydantic 或 Vite 上，GitHub 写入次数为零。真实仓库的两周观察期尚未开始。 [演练明细](m9-rehearsal.json)

| 历史样本 | 分类 | 云端调用 | 券前元 | 已验证的工具对象 | 输出证据链接 |
| --- | --- | ---: | ---: | ---: | ---: |
| vitejs/vite#22560 | feature | 1 | 0.0005660 | 0 | 0 |
| pydantic/pydantic#13465 | bug | 6 | 0.0029172 | 5 | 2 |

同一 Vite 事件重投，再换投递编号重放同一内容，三次 HTTP 请求只生成一个任务。Pydantic 样本的 5 份工具对象按 SHA-256、仓库和 Issue 创建时间核对。账本中的每次 token 用量和缓存折扣均能复算仪表盘金额。 [离线核验程序](../scripts/m9_verify.py)

分诊记录可按需展开一条供人复核的历史 Issue。它必须先被检索并实际读取，且 Agent 在时限内受限收尾、没有给出正式重复候选。服务端从通过哈希、仓库及时刻校验的历史对象构造链接。摘要列出检索排名和读取轮数，发布预览只采用原分诊答案的证据。旧记录按已有内容显示。 [开发回放及复核工作量](agent-vs-workflow.md#为什么把重复线索交给人复核)

通过收尾校验后，App 会在原文件列表的空位补充候选，最多补到两项。它按当时的源码及先前 Git 修复记录检索，打开源码行验证每个新增链接。分诊台把本地补查与收费模型轮次分列。疑似重复项旁标明 Agent 的最高检索排名和是否读取过详情。 [当前版本的配对评测](history-ranking.md)

## 服务与权限

展开「查找相似 Issue」后，仪表盘比较创建时可见的历史报告，至多补充三个链接。执行 `python scripts/pair_encoder.py --model-dir .local/m2/issue-reranker` 可在 BGE 模型旁安装经过哈希校验的语义排序模型。安装后会结合旧报告当时已有的引用和开闭状态排序。缺少这个模型时使用既有的标题与正文检索。旧演练也可用 `--bge-dir`、`--frozen-m2` 读取原始快照。 [效果、工作量与运行方式](history-ranking.md)

接收器验证原始请求的 HMAC-SHA256，绑定公开仓库名、仓库数字 ID 和安装 ID。只有已登记的 `issues.opened` 与 `issues.edited` 会触发分诊。签名验证失败会计入日志。SQLite 保存投递号、每个 Issue 的内容版本、任务租约、费用和待处理结果。较新的编辑会替代排队中的旧内容。任务失败按指数退避重试，达到次数后进入死信。 [GitHub Webhook 签名规范](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries) · [事件与权限](https://docs.github.com/en/webhooks/webhook-events-and-payloads)

默认每个仓库每小时可开始 12 个任务，每天最多预留 0.50 元，失败最多尝试 4 次。每次云端请求在发送前按输入上界预留费用，回执到达后按实结算。未确认的请求保留上界。达到单仓每日额度时任务延至下一个 UTC 日。原项目累计 20 元的总账本仍然生效。观测到模型快照或指纹变化时，队列进入暂停状态。 [仓库配置](../configs/github-app.json) · [队列和费用控制](../scripts/m9_queue.py)

| 仓库模式 | GitHub 权限 | 交付方式 |
| --- | --- | --- |
| `dry_run`（默认） | Metadata 读、Contents 读、Issues 读 | 只在本地仪表盘显示结果 |
| `comment` | 经同意后将 Issues 改为写 | 操作员确认当前预览后发布带“AI 建议，仅供参考”的评论和已核验证据链接。编辑同一 Issue 时更新 App 自己的评论 |
| `label` | 经同意后将 Issues 改为写 | 只添加本仓库已映射且已存在的标签。保留维护者的其他标签 |

配置中的仓库级书面同意与每次终端确认共同约束写入。签署预览后还要核对线上 Issue 内容，修改配置会使旧的确认失效。历史演练结果、创建时使用 `dry_run` 的任务和缺少证据链接的评论均只供本地查看。若 GitHub 执行了写入但回包中断，程序先读取已有的 App 评论或标签。无法辨认的结果进入人工核查，避免重复发帖。 [发布和反馈实现](../scripts/m9_github.py) · [GitHub App 权限选择](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/choosing-permissions-for-a-github-app)

每五分钟读取已发布评论上的 👍 / 👎，只统计已登记维护者，同一评论的撤票会在下次同步更新。建议标签采纳率的分母是带有标签建议的已发布评论版本，分子是之后由维护者加上建议标签的版本。改回比例的分母是能确认由 App 实际添加的标签，分子是后来被已登记维护者移除的标签。缺少分母时仪表盘显示“—”。 [GitHub 评论反应 API](https://docs.github.com/en/rest/reactions/reactions#list-reactions-for-an-issue-comment)

## 本机运行与上线

1. 安装 Python 3.12、Git、ripgrep、OpenSSL 和 Node 24。在仓库根目录执行下列命令，构建 React 控制台。

```sh
python -m pip install -r requirements.txt
npm --prefix dashboard ci
npm --prefix dashboard run build
```

2. 复制 `configs/github-app.json` 到私有数据目录。公开默认配置的仓库列表为空。以下条目展示一个自有仓库的登记方式，数字需换成这次安装的真实 ID。仓库名使用小写，历史索引仅接入公开仓库。维护者列表使用 GitHub 数字用户 ID。

```json
{
  "hourly_jobs": 12,
  "daily_cny": 0.5,
  "attempts": 4,
  "repositories": {
    "example/owned-project": {
      "repository_id": 101,
      "installation_id": 202,
      "mode": "dry_run",
      "maintainers": [303],
      "labels": {"bug": "bug", "feature": "enhancement"}
    }
  }
}
```

3. 注册 GitHub App，订阅 Issues，设置表中的只读权限。把相同的随机 Webhook 密钥放进服务环境 `IA_WEBHOOK_SECRET` 和 GitHub App 设置。Worker 从环境读取 `IA_APP_CLIENT_ID`、`IA_APP_PRIVATE_KEY`（PEM 文件路径）和 `DASHSCOPE_API_KEY`。安装令牌使用 RS256 短期 JWT 兑换，限定到一个仓库。后续接入写模式时，配置还须给出书面同意记录 `consent`。评论模式需要用 `bot_user_id` 标识 App 自己的评论。 [GitHub App 注册](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) · [安装身份验证](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)

4. 在同一台常驻主机分别启动接收器和一个 Worker。沿用既有的百炼身份文件及全项目累计账本。首次遇到已登记的自有仓库时，Worker 从其公开远程读取历史和默认分支，按 Issue 创建时间加载 M2 只读工具。编辑事件使用新正文，检索仍截止原创建时间。BGE 目录须含项目校验过的模型文件。

```sh
python scripts/m9_app.py serve --data-dir .local/m9 --config .local/m9/config.json
python scripts/m9_app.py worker --data-dir .local/m9 --config .local/m9/config.json --ledger-dir .local/m1 --bge-dir .local/m2/bge
```

HTTPS 反向代理只转发 `POST /webhook` 到回环地址 `127.0.0.1:8787`。仪表盘使用独立的回环地址 `127.0.0.1:8788`，显示分仓任务、费用、反馈、拦截记录及逐步展开的工具轨迹。只查看已有结果时，使用 `m9_app.py dashboard` 及相同的 `--data-dir`、`--config` 即可。

5. 先由所有者安装到 2–3 个自有公开仓库。记录首次真实投递时间和安装 ID，按 `dry_run` 连续观察至少 14 天。复核重投去重、死信、实际费用、无依据候选和维护者反馈后，再由作者联系 1–2 个项目。只有对方书面同意且单仓配置生效后，才启用相应写模式。 [供作者发送的邀请草稿](maintainer-pilot.md)

使用 `preview --job N` 检查指定输出。单独执行 `publish --job N` 并在可信终端键入新显示的确认摘要才会发起写入。两个命令均须使用相同的 `--data-dir` 与 `--config`。遇到死信应先核对任务原因和账本，遇到模型变化应先完成身份与费用核查。已有研究的模型版本保持单一。

## 测试与演练复查

```sh
python -m pytest -q
npm --prefix dashboard run build
npx --prefix dashboard playwright install chromium
npm --prefix dashboard test
python scripts/m9_verify.py --data-dir .local/m9-rehearsal --ledger-dir .local/m1 --compare docs/m9-rehearsal.json
```

最后一条用于保有两条历史演练及其私有账本的环境。集成测试覆盖实际 HTTP 接收、签名、去重、编辑和失效租约、限流、预算并发预留、快照停机、重试与死信、各模式的写权限、回包含糊时的对账以及反馈撤回。浏览器测试覆盖按仓库筛选、展开一次工具调用和窄屏布局。 [Python 集成测试](../tests/test_m9_app.py) · [浏览器测试](../dashboard/smoke.test.mjs) · [CI 工作流](../.github/workflows/test.yml)

M9 本机复核通过 87 个 Python 测试、4 个子测试和 1 个含桌面及手机宽度的浏览器集成测试。GitHub 权限与发帖逻辑使用隔离测试替身。真实百炼回执仅来自上表的本地演练。
