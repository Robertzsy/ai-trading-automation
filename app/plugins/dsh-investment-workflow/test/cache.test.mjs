import { test } from "node:test";
import assert from "node:assert/strict";
import { runInNewContext } from "node:vm";
import { createServer } from "node:http";
import { Context } from "@deepseek-ai/cordis";
import * as workflowPlugin from "../lib/index.js";
import { contextJson, collectResearchPackets, cacheWorkflowScripts } from "../../dsh-investment-tools/lib/analysis-cache.js";
import { WORKFLOW_AGENT_SCHEMAS } from "../../dsh-investment-tools/lib/analysis-workflow.js";

async function runScript(stage, args, response) {
  const calls = [];
  const result = await runInNewContext(`(async () => { ${cacheWorkflowScripts(WORKFLOW_AGENT_SCHEMAS)[stage]} })()`, {
    args, phase() {},
    async parallel(tasks) { return Promise.all(tasks.map(task => task())); },
    async pipeline(items, task) { const result = []; for (const item of items) result.push(await task(null, item)); return result; },
    async agent(prompt, options) { calls.push({ prompt, ...options }); return response(options, calls.length); },
  });
  return { calls, result };
}

test("shared collection fetches each source once and discloses partial failures", async () => {
  const urls = [], queries = [];
  const client = { async get(url) { urls.push(url); if (url.includes('history')) throw new Error('offline'); return { price: 1 }; } };
  const ctx = { web: { async search(request) { queries.push(request.query); return { sources: [{ url: 'https://example.com/notice', publishedAt: '2026-10-09' }] }; } } };
  const packet = await collectResearchPackets(ctx, client, ['00700'], 'hk', { mandate: { max_position_pct: .1 } });
  assert.equal(urls.length, 3);
  assert.equal(queries.length, 1);
  assert.equal(packet['00700'].snapshot.price, 1);
  assert.equal(packet['00700'].history.unavailable, true);
  assert.match(packet['00700'].history.error, /offline/);
  assert.equal(packet['00700'].news.items[0].published_at, '2026-10-09');
  assert.match(queries[0], /政策、资金及市场情绪/);
});

test("cancelled collection does not swallow the cancellation as a data gap", async () => {
  const controller = new AbortController(); controller.abort(new Error('stopped'));
  await assert.rejects(() => collectResearchPackets({}, {}, ['00700'], 'hk', { signal: controller.signal }), /stopped/);
});

test("real Cordis-loaded workflow collects shared news through the optional service", async () => {
  const previous = process.env.ATA_AUTONOMOUS_ROUND;
  process.env.ATA_AUTONOMOUS_ROUND = "1";
  const root = new Context(), tools = [], searches = [];
  let stageArgs;
  root.provide("tools", { register(tool) { tools.push(tool); } });
  root.provide("workflowEngine", { start(request) { stageArgs = request.args; throw new Error("stop after collection"); } });
  root.provide("web", { async search({ query }) { searches.push(query); return { sources: [{ url: "https://example.com/notice" }] }; } });
  const server = createServer((req, res) => {
    req.resume(); req.on("end", () => {
      const body = req.url === "/api/mandate" ? { mandate: {} }
        : req.url === "/api/config" ? { config: {} }
        : req.url.startsWith("/api/analysis/runs?") ? { runs: [] }
        : req.url.startsWith("/api/analysis/") ? { analysis: { status: "running", checkpoints: {} } }
        : { control: {}, holdings: [] };
      res.writeHead(200, { "Content-Type": "application/json" }); res.end(JSON.stringify({ ok: true, ...body }));
    });
  });
  try {
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    await root.plugin(workflowPlugin, { engineUrl: `http://127.0.0.1:${server.address().port}`, sharedResearch: true });
    const tool = tools.find(tool => tool.name === "investment_analysis_workflow");
    assert(tool, "the actual plugin must finish loading");
    await assert.rejects(() => tool.execute({ market: "hk", symbols: ["00700"], submit: false }, { agent: { id: "test", session: { events: [] } } }), /stop after collection/);
    assert.equal(searches.length, 1);
    assert.equal(stageArgs.packets["00700"].news.status, "ok");
    assert.equal(stageArgs.packets["00700"].news.items[0].source_url, "https://example.com/notice");
  } finally {
    await root.fiber.dispose();
    await new Promise(resolve => server.close(resolve));
    if (previous === undefined) delete process.env.ATA_AUTONOMOUS_ROUND; else process.env.ATA_AUTONOMOUS_ROUND = previous;
  }
});

test("shared serialization preserves full facts and late counterarguments", () => {
  const evidence = Array.from({ length: 60 }, (_, id) => ({ id: 'E' + id, source: 'https://example.com/' + id, claim: '事实'.repeat(2500) + '末尾披露：公司存在重大诉讼' }));
  const views = Array.from({ length: 9 }, (_, role) => ({ role, assessment: '意见'.repeat(2500) + '反证：核心订单取消，原投资逻辑失效', evidence_ids: ['E59'] }));
  const citation = 'https://example.com/news?source=' + 'a'.repeat(2000);
  const parsed = JSON.parse(contextJson({ evidence, views, news: { source_url: citation, canonical_url: citation } }));
  assert.equal(parsed.evidence.length, 60);
  assert.equal(parsed.views.length, 9);
  assert.equal(parsed.evidence[59].id, 'E59');
  assert.equal(parsed.evidence[59].source, 'https://example.com/59');
  assert.deepEqual(parsed.views[8].evidence_ids, ['E59']);
  assert.equal(parsed.news.source_url, citation);
  assert.equal(parsed.news.canonical_url, citation);
  assert.equal(parsed.evidence[59].claim, evidence[59].claim);
  assert.equal(parsed.views[8].assessment, views[8].assessment);
});

test("four base roles receive the identical evidence prefix and original schema", async () => {
  const { calls } = await runScript('base_research', { symbols: ['00700'], market: 'hk', roles: ['a','b','c','d'], role_instructions: { a:'技术',b:'基本面',c:'新闻',d:'情绪' }, packets: { '00700': { symbol: '00700', history: { rows: [1,2,3] } } } }, () => ({ summary:'ok' }));
  assert.equal(calls.length, 4);
  assert.equal(new Set(calls.map(call => call.prompt.split('<role_instruction>')[0])).size, 1);
  assert(calls.every(call => call.schema.required.includes('data_quality')));
  assert(calls.every(call => call.prompt.includes('investment_web_search')));
  assert(calls.every(call => call.prompt.includes('禁止直接调用 web_search')));
  assert(calls.every(call => call.prompt.includes('不代表事件覆盖完整')));
  assert(calls.every(call => !call.prompt.includes('不超过 600 字') && !call.prompt.includes('只有关键材料缺失')));
});

test("a refetch changes only the runtime tail, never the cached evidence prefix", async () => {
  const build = () => ({
    symbol: '00700', market: 'hk', schema_version: 1,
    fundamentals: {
      ok: true, provider: 'akshare:em', status: 'ok',
      cached: false, fetched_at: '2026-10-09T16:45:17+00:00', degraded: false,
      attempts: [{ provider: 'akshare:em', status: 'selected', elapsed_ms: 2390 }],
      records: [{ period: '2026Q2', metrics: { revenue: { value: 1, unit: 'CNY' } } }],
    },
    history: { ok: true, count: 60, elapsed_ms: 812, attempts: ['history'], data: [{ close: 1 }] },
    news: { status: 'ok', items: [{ title: '公告', source_url: 'https://example.com/a' }] },
    daily_events: [{ event: '财报预约披露' }],
    snapshot: { price: 1 },
  });
  const args = refPacket => ({ symbols: ['00700'], market: 'hk', roles: ['technical_analyst'],
    role_instructions: { technical_analyst: '技术' }, packets: { '00700': refPacket } });
  const first = await runScript('base_research', args(build()), () => ({ summary: 'ok' }));
  const refetched = build();
  refetched.fundamentals.cached = true;
  refetched.fundamentals.fetched_at = '2026-10-10T01:23:45+00:00';
  refetched.fundamentals.attempts[0].elapsed_ms = 3456;
  refetched.history.elapsed_ms = 999;
  refetched.history.attempts = ['history', 'history-retry'];
  const second = await runScript('base_research', args(refetched), () => ({ summary: 'ok' }));

  const stable = call => call.prompt.split('</shared_evidence>')[0];
  assert.equal(stable(first.calls[0]), stable(second.calls[0]));
  const evidence = JSON.parse(first.calls[0].prompt.split('<shared_evidence>\n')[1].split('\n</shared_evidence>')[0]);
  assert.deepEqual(evidence.fundamentals.records, refetched.fundamentals.records);
  assert.equal(evidence.fundamentals.cached, undefined);
  assert.equal(evidence.history.elapsed_ms, undefined);
  assert.match(first.calls[0].prompt, /<runtime_metadata>\{"fundamentals":\{"attempts":\[.*"cached":false.*"fetched_at":"2026-10-09T16:45:17\+00:00"/);
  assert.match(second.calls[0].prompt, /<runtime_metadata>\{"fundamentals":\{"attempts":\[.*"cached":true/);
  // Stable facts stay ahead of intraday and news material so a new headline or price tick is the last byte to change.
  const order = ['"fundamentals"', '"history"', '"snapshot"', '"daily_events"', '"news"'].map(key => evidence && first.calls[0].prompt.indexOf(key));
  assert.deepEqual([...order].sort((a, b) => a - b), order);
});

test("research manager retains every debate round and shares exactly the same base material", async () => {
  const { calls } = await runScript('research_debate', { research: [{ symbol:'00700', analyses:[{ evidence:[{id:'E1'}] }] }], rounds:3, mandate:{}, holdings:{} }, options => options.label.includes('manager') ? { verdict:'HOLD' } : { side:options.label, thesis:'理由'.repeat(2500) + '反证：订单取消', evidence_ids:['E1'] });
  assert.equal(calls.length, 8);
  const manager = calls.find(call => call.label.endsWith('research-manager'));
  assert.equal(manager.prompt.split('</shared_evidence>')[0], calls[0].prompt.split('</shared_evidence>')[0]);
  assert.match(manager.prompt, /bear-r3/);
  assert.match(manager.prompt, /bull-r3/);
  assert.equal(manager.prompt.match(/反证：订单取消/g)?.length, 6);
  assert(manager.schema.required.includes('verdict'));
});

test("risk manager receives all nine opinions without double-encoding the material", async () => {
  const { calls } = await runScript('risk_review', { draft:{ summary:'保留现金' }, portfolio:{}, mandate:{}, rounds:3 }, options => ({ role:options.label, assessment:'意见'.repeat(2500), evidence_ids:['E1'] }));
  assert.equal(calls.length, 10);
  const manager = calls.at(-1);
  assert.equal(manager.prompt.split('</shared_evidence>')[0], calls[0].prompt.split('</shared_evidence>')[0]);
  for (const role of ['aggressive','conservative','neutral']) assert.match(manager.prompt, new RegExp('risk-' + role + '-r3'));
  const material = manager.prompt.split('<shared_evidence>\n')[1].split('\n</shared_evidence>')[0];
  assert.equal(JSON.parse(material).draft.summary, '保留现金');
});

test("a failed debate child prevents downstream manager and trader calls", async () => {
  let calls = 0;
  await assert.rejects(runScript("research_debate", { research: [{ symbol: "00700", analyses: [] }], rounds: 1, mandate: {}, holdings: {} }, () => (++calls === 1 ? null : { side: "bear" })), /停止后续经理/);
  assert.equal(calls, 2);
});

test("a failed risk child prevents the risk manager from running", async () => {
  let calls = 0;
  await assert.rejects(runScript("risk_review", { draft: {}, portfolio: {}, mandate: {}, rounds: 1 }, () => (++calls === 1 ? null : { role: "neutral" })), /停止后续经理/);
  assert.equal(calls, 3);
});
