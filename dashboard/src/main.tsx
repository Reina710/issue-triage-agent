import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";

type Job = {
  id: number;
  repo: string;
  issue: number;
  title: string;
  updated: string;
  state: string;
  tries: number;
  reason: string | null;
  fee: number;
};
type Activity = {
  at: number;
  repo: string;
  job: number | null;
  kind: string;
  n: number;
};
type Cost = { day: string; confirmed: number; unconfirmed: number };
type Summary = {
  repositories: Record<string, string>;
  states: Record<string, number>;
  jobs: Job[];
  costs: Cost[];
  events: Activity[];
  paused: string | null;
  feedback: {
    up: number;
    down: number;
    reverted: number;
    applied: number;
    adopted: number;
    suggested: number;
  };
};
type Detail = {
  can_search_similar?: boolean;
  reported_source?: { path: string; url: string; ref: string };
  answer: {
    label: string;
    needs_info: boolean;
    reply_draft: string;
    missing_info: string[];
    duplicates: { issue: number }[];
    files: { path: string }[];
  };
  links: string[];
  duplicate_evidence?: { issue: number; url: string; best_rank: number | null; read: boolean }[];
  candidate_searches?: { name: string; refs: string[]; error: string | null }[];
  review_issue?: {
    issue: number;
    url: string;
    search_step: number;
    rank: number;
    read_step: number;
  } | null;
  steps: {
    step: number;
    decision: string;
    tokens: number;
    tools: { name: string; refs: string[]; error: string | null }[];
  }[];
  source: string;
};
type View = "overview" | "issues" | "guards";
const views: Record<View, string> = {
  overview: "概览",
  issues: "分诊记录",
  guards: "运行日志",
};
const stateNames: Record<string, string> = {
  queued: "排队中",
  running: "处理中",
  done: "已完成",
  dead: "死信",
  superseded: "已被编辑替代",
  review: "待核查",
  disabled: "仓库已停用",
};
const events: Record<string, string> = {
  invalid_signature: "签名未通过",
  unknown_tool: "未授权的工具",
  ungrounded: "剔除无证据的引用",
  invalid_arguments: "工具参数无效",
  time_scope_mismatch: "超出时间范围",
  ModelChanged: "模型版本变化",
  DailyLimit: "已达到每日预算",
};
const numberFmt = (v: number) => v.toLocaleString("zh-CN");
const money = (v: number) => "¥" + v.toFixed(5);
const ratio = (a: number, b: number) =>
  b ? ((100 * a) / b).toFixed(1) + "%" : "—";
async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const r = await fetch(path, { signal, cache: "no-store" });
  if (!r.ok) throw Error("请求失败，HTTP " + r.status);
  return (await r.json()) as T;
}
function Series({ rows }: { rows: Cost[] }) {
  if (!rows.length)
    return <p className="empty">有计费回执后，可在这里查看每日费用。</p>;
  const max = Math.max(
    ...rows.map((x) => x.confirmed + x.unconfirmed),
    0.00001,
  );
  const x = (i: number) =>
    rows.length === 1 ? 245 : 30 + (i * 430) / (rows.length - 1);
  const y = (v: number) => 96 - (78 * v) / max;
  const points = rows.map((r, i) => x(i) + "," + y(r.confirmed)).join(" ");
  return (
    <>
      <svg
        className="series"
        viewBox="0 0 500 110"
        role="img"
        aria-label="已确认的每日云费"
      >
        {[18, 57, 96].map((n) => (
          <line key={n} x1="24" x2="470" y1={n} y2={n} className="gridline" />
        ))}
        <polyline
          points={points}
          fill="none"
          stroke="#137965"
          strokeWidth="3"
        />
        {rows.map((r, i) => (
          <circle
            key={r.day}
            cx={x(i)}
            cy={y(r.confirmed)}
            r="3.5"
            fill="#137965"
          >
            <title>{r.day + " " + money(r.confirmed)}</title>
          </circle>
        ))}
      </svg>
      <div className="range">
        <span>{rows[0].day}</span>
        <span>{rows[rows.length - 1].day}</span>
      </div>
      <details className="costs">
        <summary>逐日金额</summary>
        <table>
          <thead>
            <tr>
              <th>日期（UTC）</th>
              <th>已确认</th>
              <th>未确认上界</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.day}>
                <td>{r.day}</td>
                <td>{money(r.confirmed)}</td>
                <td>{money(r.unconfirmed)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </>
  );
}
type SimilarReport = { issue: number; title: string; url: string; title_match: boolean; body_match: boolean;
  incident_comparison?: { original_position: number; incoming: string; previous: string };
  shared_repro?: boolean; shared_symbol?: boolean; mentioned?: boolean; history_link?: boolean; semantic_scored?: boolean };

function SimilarReports({ id }: { id: number }) {
  const [opened, setOpened] = useState(false);
  const [rows, setRows] = useState<SimilarReport[] | null>(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!opened || rows !== null) return;
    const controller = new AbortController();
    setError(false);
    read<{ candidates: SimilarReport[] }>(`/api/jobs/${id}/similar`, controller.signal)
      .then((data) => { if (!controller.signal.aborted) setRows(data.candidates); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [id, opened, rows, attempt]);
  return (
    <details className="step" onToggle={(event) => setOpened(event.currentTarget.open)}>
      <summary>查找相似 Issue</summary>
      {opened && (error ? (
        <p role="status">历史检索暂不可用。 <button onClick={() => setAttempt(attempt + 1)}>重试</button></p>
      ) : rows === null ? (
        <p role="status">正在检索历史报告，首次查询需加载本地索引…</p>
      ) : rows.length === 0 ? (
        <p>没有可补充的历史候选。</p>
      ) : (
        <ul aria-label="供人工比较的历史报告">
          {rows.map((row) => <li key={row.issue}>
            <a href={row.url} target="_blank" rel="noreferrer">#{row.issue} {row.title}</a>
            <small>{row.mentioned ? " · 新报告提及此 Issue" : row.history_link ? " · 更早的报告指向此 Issue" :
              row.shared_repro ? " · 共享复现链接" : row.shared_symbol ? " · 共享代码标识符" :
              row.title_match && row.body_match ? " · 标题检索与全文检索" :
              row.body_match ? " · 全文检索" : row.title_match ? " · 标题检索" : row.semantic_scored ? " · 语义检索" : " · 原分诊轨迹"}</small>
            {row.incident_comparison && (
              <details className="incident-comparison">
                <summary>对照报告原文 · 试验排序前第 {row.incident_comparison.original_position} 位</summary>
                <p><strong>新报告</strong> {row.incident_comparison.incoming}</p>
                <p><strong>历史报告</strong> {row.incident_comparison.previous}</p>
              </details>
            )}
          </li>)}
        </ul>
      ))}
    </details>
  );
}

function JobDetail({ id }: { id: number }) {
  const [info, setInfo] = useState<Detail | null>(null),
    [err, setErr] = useState("");
  useEffect(() => {
    const ctl = new AbortController();
    setInfo(null);
    setErr("");
    read<Detail>("/api/jobs/" + id, ctl.signal)
      .then(setInfo)
      .catch((e) => {
        if (!ctl.signal.aborted) setErr(String(e.message));
      });
    return () => ctl.abort();
  }, [id]);
  if (!info) return <p role="status">{err || "正在读取分诊轨迹…"}</p>;
  const { answer } = info;
  return (
    <div className="detail">
      <div className="panel-head">
        <h3>分诊结果</h3>
        <span className="tag">{answer.label}</span>
      </div>
      {info.source === "historical_rehearsal" && (
        <p className="subtle">历史样本演练</p>
      )}
      {answer.reply_draft && <p className="draft">{answer.reply_draft}</p>}
      {answer.missing_info.length > 0 && (
        <p>待补信息 · {answer.missing_info.join(" / ")}</p>
      )}
      {answer.duplicates.length > 0 && (
        <div>
          <p>疑似重复</p>
          <ul>
            {answer.duplicates.map(({ issue }) => {
              const proof = info.duplicate_evidence?.find((d) => d.issue === issue);
              if (!proof) return <li key={issue}>#{issue}</li>;
              return (
                <li key={issue}>
                  <a href={proof.url} target="_blank" rel="noreferrer">#{issue}</a>
                  {proof.best_rank !== null && ` · 最高检索排名第 ${proof.best_rank} 位`}
                  {proof.read ? " · 已读取历史详情" : " · 仅有检索结果"}
                </li>
              );
            })}
          </ul>
        </div>
      )}
      {answer.files.length > 0 && (
        <p>候选文件 · {answer.files.map((a) => a.path).join("、")}</p>
      )}
      {info.reported_source && (
        <p>报告人点名的源码 · <a href={info.reported_source.url} target="_blank" rel="noreferrer">
          {info.reported_source.path}
        </a></p>
      )}
      {info.review_issue && (
        <details className="step">
          <summary>查看供人工复核的历史 Issue</summary>
          <p>
            <a href={info.review_issue.url} target="_blank" rel="noreferrer">
              #{info.review_issue.issue}
            </a>
            {" · "}
            第 {info.review_issue.search_step} 轮检索排名第 {info.review_issue.rank}，
            第 {info.review_issue.read_step} 轮已读取。Agent 达到运行上限时未给出重复候选。
          </p>
        </details>
      )}
      {info.can_search_similar && <SimilarReports key={id} id={id} />}
      {info.links.length > 0 && (
        <div className="refs">
          {info.links.map((l) => (
            <a key={l} href={l} target="_blank" rel="noreferrer">
              {l.replace("https://github.com/", "")}
            </a>
          ))}
        </div>
      )}
      <h3>工具轨迹</h3>
      {info.steps.length === 0 ? (
        <p className="subtle">本条没有工具调用。</p>
      ) : (
        info.steps.map((s) => (
          <details className="step" key={s.step}>
            <summary>
              第 {s.step} 轮 ·{" "}
              {s.tools.map((t) => t.name).join("、") || s.decision}{" "}
              <small>{s.tokens} token</small>
            </summary>
            <p>{s.decision}</p>
            {s.tools.map((t, i) => (
              <p key={i}>
                {t.name}
                {t.error ? " · " + t.error : ""}
                {t.refs.length ? " · " + t.refs.join("、") : ""}
              </p>
            ))}
          </details>
        ))
      )}
      {!!info.candidate_searches?.length && (
        <details className="step">
          <summary>查看本地证据补查（{info.candidate_searches.length} 次）</summary>
          {info.candidate_searches.map((s, i) => (
            <p key={i}>{s.name} · {s.error || s.refs.join("、") || "无命中"}</p>
          ))}
        </details>
      )}
    </div>
  );
}
function Records({ jobs }: { jobs: Job[] }) {
  const [open, setOpen] = useState<number | null>(null);
  if (!jobs.length)
    return <p className="empty">还没有收到已登记仓库的 Issue。</p>;
  return (
    <div className="records">
      {jobs.map((j) => (
        <article key={j.id}>
          <button
            className="record"
            disabled={j.state !== "done"}
            aria-expanded={open === j.id}
            onClick={() => setOpen(open === j.id ? null : j.id)}
          >
            <span>
              <small>
                {j.repo} #{j.issue}
              </small>
              <strong>{j.title}</strong>
            </span>
            <span className="right">
              <span className={"badge " + j.state}>
                {stateNames[j.state] || j.state}
              </span>
              <small>{money(j.fee)}</small>
            </span>
          </button>
          {j.reason && <p className="reason">{events[j.reason] || j.reason}</p>}
          {open === j.id && <JobDetail id={j.id} />}
        </article>
      ))}
    </div>
  );
}
function Tile({
  name,
  value,
  detail,
}: {
  name: string;
  value: ReactNode;
  detail: string;
}) {
  return (
    <div className="tile">
      <span>{name}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </div>
  );
}
function Console() {
  const [view, setView] = useState<View>("overview"),
    [repo, setRepo] = useState(""),
    [version, setVersion] = useState(0),
    [data, setData] = useState<Summary | null>(null),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(true);
  useEffect(() => {
    const ctl = new AbortController();
    setError("");
    setLoading(true);
    read<Summary>(
      "/api/overview" + (repo ? "?repo=" + encodeURIComponent(repo) : ""),
      ctl.signal,
    )
      .then((x) => {
        setData(x);
        setLoading(false);
      })
      .catch((e) => {
        if (!ctl.signal.aborted) {
          setError(e.message);
          setLoading(false);
        }
      });
    return () => ctl.abort();
  }, [repo, version]);
  const states = data?.states || {},
    f = data?.feedback;
  return (
    <div className="shell">
      <aside>
        <div className="brand">
          <span className="mark" aria-hidden="true">
            ↳
          </span>
          Issue 分诊台
        </div>
        <nav aria-label="工作区">
          {(Object.keys(views) as View[]).map((k) => (
            <button
              key={k}
              className={view === k ? "active" : ""}
              aria-current={view === k ? "page" : undefined}
              onClick={() => setView(k)}
            >
              {views[k]}
            </button>
          ))}
        </nav>
        <div className="side-foot">
          <span aria-hidden="true">●</span> 本地只读控制台
        </div>
      </aside>
      <main>
        <header>
          <h1>{views[view]}</h1>
          <div className="filters">
            <label>
              <span>仓库</span>
              <select
                value={repo}
                onChange={(e) => {
                  setData(null);
                  setRepo(e.target.value);
                }}
              >
                <option value="">全部仓库</option>
                {Object.keys(data?.repositories || {}).map((r) => (
                  <option key={r}>{r}</option>
                ))}
              </select>
            </label>
            <button
              className="refresh"
              onClick={() => setVersion((n) => n + 1)}
            >
              刷新
            </button>
          </div>
        </header>
        {error && (
          <p role="alert" className="alert">
            {error}
          </p>
        )}
        {loading && (
          <p role="status" className="subtle">
            正在读取记录…
          </p>
        )}
        {data && (
          <>
            {data.paused && (
              <p className="alert">
                分诊已暂停 · {events[data.paused] || data.paused}
              </p>
            )}
            {view === "overview" && (
              <>
                <div className="tiles">
                  <Tile
                    name="分诊任务"
                    value={numberFmt(
                      Object.values(states).reduce((a, b) => a + b, 0),
                    )}
                    detail={(states.done || 0) + " 条已完成"}
                  />
                  <Tile
                    name="队列中"
                    value={(states.queued || 0) + (states.running || 0)}
                    detail={(states.running || 0) + " 条处理中"}
                  />
                  <Tile
                    name="已确认云费"
                    value={money(
                      data.costs.reduce((a, x) => a + x.confirmed, 0),
                    )}
                    detail="百炼券前费用"
                  />
                </div>
                <div className="split">
                  <section>
                    <h2>每日云费</h2>
                    <Series rows={data.costs} />
                  </section>
                  <section>
                    <h2>维护者反馈</h2>
                    {f && (
                      <dl>
                        <div>
                          <dt>赞同 / 反对</dt>
                          <dd>
                            {f.up} / {f.down}
                          </dd>
                        </div>
                        <div>
                          <dt>建议标签采纳率</dt>
                          <dd>
                            {ratio(f.adopted, f.suggested)}{" "}
                            <small>
                              ({f.adopted}/{f.suggested})
                            </small>
                          </dd>
                        </div>
                        <div>
                          <dt>标签被移除比例</dt>
                          <dd>
                            {ratio(f.reverted, f.applied)}{" "}
                            <small>
                              ({f.reverted}/{f.applied})
                            </small>
                          </dd>
                        </div>
                      </dl>
                    )}
                  </section>
                </div>
                <section>
                  <div className="panel-head">
                    <h2>最近分诊</h2>
                    <button className="link" onClick={() => setView("issues")}>
                      查看全部 →
                    </button>
                  </div>
                  <Records jobs={data.jobs.slice(0, 5)} />
                </section>
              </>
            )}
            {view === "issues" && (
              <section>
                <h2>最近 200 条任务</h2>
                <Records jobs={data.jobs} />
              </section>
            )}
            {view === "guards" && (
              <section>
                <h2>拦截与运行异常</h2>
                {data.events.length ? (
                  <div className="scroll">
                    <table>
                      <thead>
                        <tr>
                          <th>时间</th>
                          <th>仓库</th>
                          <th>事件</th>
                          <th>次数</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.events.map((a, i) => (
                          <tr key={i}>
                            <td>
                              {new Date(a.at * 1000).toLocaleString("zh-CN")}
                            </td>
                            <td>{a.repo || "Webhook"}</td>
                            <td>{events[a.kind] || a.kind}</td>
                            <td>{a.n}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="empty">当前范围内没有记录到拦截或异常。</p>
                )}
              </section>
            )}
          </>
        )}
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<Console />);
