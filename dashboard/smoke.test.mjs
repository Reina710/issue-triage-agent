import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import test from "node:test";
import { chromium } from "playwright";

test("repository selection, job replay, guard log and narrow screen", async () => {
  const repo = "example/demo";
  const detail = {
    can_search_similar: true,
    reported_source: { path: "src/parser.ts", ref: "src/parser.ts:1-3",
      url: "https://github.com/example/demo/blob/" + "a".repeat(40) + "/src/parser.ts#L1-L3" },
    answer: {
      label: "docs",
      reply_draft: "Review the example.",
      missing_info: [],
      duplicates: [],
      files: [],
    },
    source: "historical_rehearsal",
    candidate_searches: [{ name: "search_code", refs: ["src/example.ts:3-5"], error: null }],
    links: [],
    review_issue: {
      issue: 1,
      url: "https://github.com/example/demo/issues/1",
      search_step: 1,
      rank: 2,
      read_step: 2,
    },
    steps: [
      {
        step: 1,
        decision: "tool_result",
        tokens: 81,
        tools: [{ name: "search_issues", refs: ["issue#9", "issue#1"], error: null }],
      },
      {
        step: 2,
        decision: "tool_result",
        tokens: 86,
        tools: [{ name: "read_issue", refs: ["issue#1"], error: null }],
      },
      {
        step: 3,
        decision: "tool_result",
        tokens: 80,
        tools: [{ name: "search_docs", refs: ["README.md:1-3"], error: null }],
      },
      {
        step: 4,
        decision: "finalized",
        tokens: 65,
        tools: [{ name: "finish", refs: [], error: null }],
      },
    ],
  };
  const summary = {
    repositories: { [repo]: "dry_run" },
    states: { done: 1 },
    costs: [{ day: "2026-09-01", confirmed: 0.002, unconfirmed: 0 }],
    paused: null,
    feedback: {
      up: 0,
      down: 0,
      reverted: 0,
      applied: 0,
      adopted: 0,
      suggested: 0,
    },
    events: [{ at: 1000, repo, kind: "invalid_arguments", n: 1 }],
    jobs: [
      {
        id: 1,
        repo,
        issue: 2,
        title: "Example documentation",
        state: "done",
        fee: 0.002,
        tries: 1,
      },
    ],
  };
  let filter = false;
  let searches = 0;
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    if (url.pathname === "/api/overview") {
      filter ||= url.searchParams.get("repo") === repo;
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify(summary));
      return;
    }
    if (url.pathname === "/api/jobs/1") {
      res.end(JSON.stringify(detail));
      return;
    }
    if (url.pathname === "/api/jobs/1/similar") {
      searches += 1;
      res.end(JSON.stringify({ candidates: [{ issue: 5, title: "Earlier array report",
        url: "https://github.com/example/demo/issues/5", title_match: true, body_match: true, history_link: true,
        incident_comparison: { original_position: 4, incoming: "Array loses <last> element", previous: "Last item disappears during merge" }
      }] }));
      return;
    }
    const assets = {
      "/": "index.html",
      "/app.js": "app.js",
      "/style.css": "style.css",
    };
    if (!(url.pathname in assets)) {
      res.writeHead(404).end();
      return;
    }
    res.setHeader(
      "Content-Type",
      {
        "/": "text/html; charset=utf-8",
        "/app.js": "text/javascript",
        "/style.css": "text/css",
      }[url.pathname],
    );
    res.end(
      await readFile(
        new URL("./dist/" + assets[url.pathname], import.meta.url),
      ),
    );
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({
      executablePath: process.env.IA_BROWSER_PATH || undefined,
    });
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto("http://127.0.0.1:" + server.address().port);
    await page.getByText("Example documentation").waitFor();
    await page.getByRole("combobox").selectOption(repo);
    await page.getByText("Example documentation").waitFor();
    assert.equal(filter, true);
    await page.getByRole("button", { name: "查看全部 →" }).click();
    await page.getByRole("button", { name: /Example documentation/ }).click();
    await page.getByText("Review the example.").waitFor();
    assert.equal(await page.getByRole("link", { name: "src/parser.ts", exact: true }).getAttribute("href"), detail.reported_source.url);
    assert.equal(await page.getByText(/候选文件/).count(), 0);
    assert.equal(searches, 0);
    await page.getByText("查找相似 Issue").click();
    const similarLink = page.getByRole("link", { name: "#5 Earlier array report" });
    assert.equal(await similarLink.getAttribute("href"), "https://github.com/example/demo/issues/5");
    await page.getByText("· 更早的报告指向此 Issue").waitFor();
    await page.getByText("对照报告原文 · 试验排序前第 4 位").click();
    await page.getByText(/Array loses <last> element/).waitFor();
    await page.getByText(/Last item disappears during merge/).waitFor();
    await page.getByText("查找相似 Issue").click();
    await page.getByText("查找相似 Issue").click();
    assert.equal(searches, 1);
    const candidateLink = page.getByRole("link", { name: "#1", exact: true });
    assert.equal(await candidateLink.count(), 0);
    await page.getByText("查看供人工复核的历史 Issue").click();
    await page.getByText("查看本地证据补查（1 次）").click();
    await page.getByText("search_code · src/example.ts:3-5").waitFor();
    assert.equal(
      await candidateLink.getAttribute("href"),
      detail.review_issue.url,
    );
    assert.equal(await page.getByText("疑似重复", { exact: true }).count(), 0);
    await page.locator("summary").filter({ hasText: "search_docs" }).click();
    await page.getByText("search_docs · README.md:1-3").waitFor();
    await page.getByRole("button", { name: "运行日志" }).click();
    await page.getByRole("cell", { name: "工具参数无效" }).waitFor();
    detail.answer.duplicates = [{ issue: 9 }];
    detail.review_issue = null;
    detail.duplicate_evidence = [{ issue: 9, url: "https://github.com/example/demo/issues/9", best_rank: 2, read: false }];
    await page.getByRole("button", { name: "分诊记录", exact: true }).click();
    await page.getByRole("button", { name: /Example documentation/ }).click();
    await page.getByText(/最高检索排名第 2 位 · 仅有检索结果/).waitFor();
    assert.equal(await page.getByRole("link", { name: "#9", exact: true }).getAttribute("href"), detail.duplicate_evidence[0].url);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: "概览", exact: true }).click();
    await page.getByRole("heading", { name: "每日云费" }).waitFor();
    assert.equal(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
      true,
    );
    assert.deepEqual(errors, []);
  } finally {
    if (browser) await browser.close();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
