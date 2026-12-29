import { workflowOptions } from "../lib/index.js";
import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import { DEFAULT_SCHEMA, Type, load } from "js-yaml";
import { Context } from "@deepseek-ai/cordis";
import { AgentRegistry } from "@deepseek-ai/dsh-agent";
import { ToolRuntime, defineTool, validateJsonSchemaValue } from "@deepseek-ai/dsh-tools";
import { createScope, scopeTarget } from "@deepseek-ai/dsh-scope";
import PtcWorkflowEngine from "@deepseek-ai/dsh-workflow-ptc";
import NodePtcRuntime from "@deepseek-ai/dsh-ptc-runtime-node";
import LocalSubprocessRuntime from "@deepseek-ai/dsh-subprocess-local";
import LocalFileSystem from "@deepseek-ai/dsh-fs-local";
import { registerAnalysisWorkflow, WORKFLOW_AGENT_SCHEMAS } from "../../dsh-investment-tools/lib/analysis-workflow.js";
import { configureStrategySchemas } from "../../dsh-investment-tools/lib/strategy-entry.js";
import { analystSchemas } from "../../dsh-investment-tools/lib/strategy-skill.js";

// Exercise the released shared-evidence scripts and the migrated production
// dedup override through real managed PTC processes, IPC, scope and tool hooks.
// All provider answers and research sources are local deterministic fixtures.
const targets = Array.from({ length: 8 }, (_, i) => "OFFLINE" + String(i).padStart(2, "0"));
const stages = ["base_research", "research_debate", "portfolio_draft", "risk_review", "final_decision"];
const yamlSchema = DEFAULT_SCHEMA.extend([
  new Type("tag:yaml.org,2002:js", { kind: "scalar", construct: value => value }),
]);
const allRows = node => !node || typeof node !== "object" ? [] : [node, ...Object.values(node).flatMap(allRows)];

async function productionConfig() {
  const patch = load(await readFile(new URL("../../../profiles/investment/product/cordis.patch.yml", import.meta.url), "utf8"), { schema: yamlSchema });
  const workflow = allRows(patch).filter(row => row?.id === "investment-analysis-workflow");
  assert.equal(workflow.length, 1);
  const ptc = patch.filter(row => row?.id === "workflow-ptc");
  assert.equal(ptc.length, 1, "the shipped headless host must set its PTC pool explicitly");
  const maxConcurrentAgents = ptc[0].config?.maxConcurrentAgents;
  assert.ok(Number.isSafeInteger(maxConcurrentAgents) && maxConcurrentAgents > 0 && maxConcurrentAgents <= 8);
  // The migrated root patch contains this single approved workflow override.
  // Keep it explicit without making the test depend on a user's home or keys.
  const rootOverride = { id: "investment-analysis-workflow", config: { deduplicateResearch: true } };
  const options = workflowOptions(rootOverride.config);
  assert.equal(options.sharedResearch, true);
  assert.equal(options.deduplicateResearch, true);
  assert.equal(options.strictEvidence, false);
  assert.equal(options.lightweightResults, true);
  assert.equal(options.researchRoles, false);
  assert.equal(options.researchPolicy, "off");
  assert.equal(options.singleConversationBaseResearch, false);
  return { options, maxConcurrentAgents };
}

function output(schema, key = "", symbol = targets[0]) {
  if (schema.enum) return schema.enum.includes("HOLD") ? "HOLD" : schema.enum[0];
  if (schema.const !== undefined) return schema.const;
  if (schema.type === "object") return Object.fromEntries(Object.entries(schema.properties ?? {}).map(([name, value]) => [name, output(value, name, symbol)]));
  if (schema.type === "array") return key === "decisions" ? targets.map(code => output(schema.items, "", code)) : key === "evidence" ? [output(schema.items, "", symbol)] : [];
  if (schema.type === "number" || schema.type === "integer") return key === "confidence" ? 0.8 : 0;
  if (schema.type === "boolean") return true;
  if (schema.type === "string") return key === "symbol" ? symbol : "Synthetic offline fixture";
  return null;
}

test("DSH enforces the skill's score bounds and rejects a second action or sizing opinion", () => {
  const base = analystSchemas(WORKFLOW_AGENT_SCHEMAS.baseResearch).fundamentals_analyst;
  const row = { ...output(base), scores: { growth: 0, earnings_quality: 10, valuation: null } };
  assert.deepEqual(validateJsonSchemaValue(base, row), []);
  for (const growth of [-1, 11, 7.5, "7", false]) {
    assert.ok(validateJsonSchemaValue(base, { ...row, scores: { ...row.scores, growth } }).length);
  }
  const contracts = structuredClone(WORKFLOW_AGENT_SCHEMAS);
  configureStrategySchemas(contracts);
  const ballot = { ...output(contracts.trader), intent: "probe" };
  const managers = [contracts.portfolio, contracts.riskManager, contracts.finalDecision]
    .map(s => s.properties.decisions.items);
  for (const schema of [contracts.trader, ...managers]) {
    assert.deepEqual(validateJsonSchemaValue(schema, ballot), []);
    for (const extra of [{ action: "BUY" }, { strategy_effect: "neutral" }, { intent: "unknown" }]) {
      assert.ok(validateJsonSchemaValue(schema, { ...ballot, ...extra }).length);
    }
  }
  const sale = { ...ballot, intent: "sell", target_weight: .02 };
  for (const schema of managers) assert.deepEqual(validateJsonSchemaValue(schema, sale), []);
  for (const extra of [{ intent: "hold" }, { intent: "sell" }, { target_weight: .02 }]) {
    assert.ok(validateJsonSchemaValue(contracts.trader, { ...ballot, ...extra }).length);
  }
});

function durableRun() {
  const state = { cycle_id: "production-8", market: "us", status: "running", checkpoints: {}, output_language: "en", submit: false };
  const archives = {}, stageStarts = [], providerCalls = Object.fromEntries(stages.map(stage => [stage, 0]));
  const allowedPosts = new Set(["/api/research/plan", ...["start", "update", "archive", "checkpoint", "fail", "events"].map(action => "/api/analysis/runs/" + action)]);
  let currentStage;
  const client = {
    async get(path) {
      if (path === "/api/status") return { control: {} };
      if (path.startsWith("/api/portfolio/")) return { cash: 0, total_equity: 10000, holdings: [] };
      if (path === "/api/mandate") return { mandate: {} };
      if (path === "/api/config") return { config: { autonomous: { max_universe_size: targets.length } } };
      if (path.startsWith("/api/analysis/runs?")) return { runs: [] };
      if (path.startsWith("/api/analysis/run?")) return { analysis: structuredClone(state) };
      if (path.startsWith("/api/analysis/evidence?")) return { evidence: structuredClone(archives[new URLSearchParams(path.split("?")[1]).get("stage")]) };
      if (path.startsWith("/api/research/plan?")) return { found: false };
      if (state.scheduled_slot && /^\/api\/(market|research)\//.test(path)) return {ok:true,data:[]};
      assert.fail("Unexpected offline engine GET: " + path);
    },
    async post(path, body) {
      assert.ok(allowedPosts.has(path), "Unexpected offline engine POST: " + path);
      if (body.event === "stage_start") { currentStage = body.stage; stageStarts.push(currentStage); }
      if (path.endsWith("/archive")) Object.assign(archives, structuredClone(body.stages));
      if (path.endsWith("/checkpoint")) {
        Object.assign(archives, structuredClone(body.archives));
        state.checkpoints[body.stage] = structuredClone(body);
      }
      if (body.event === "execution_ready") { state.status = "ready_for_execution"; state.decisions = structuredClone(body.decisions); }
      if (path.endsWith("/fail") && state.status !== "cancelled") { state.status = "failed"; state.error = body.error; }
      return { analysis: structuredClone(state), archive_dir:"fixture" };
    },
    async issue() { assert.fail("Offline analysis must never submit orders or start screening"); },
  };
  return { state, archives, stageStarts, providerCalls, client, get currentStage() { return currentStage; } };
}

async function harness(durable, { failStage, holdResults = false } = {}) {
  const { options, maxConcurrentAgents } = await productionConfig();
  if (durable.state.scheduled_slot) Object.assign(options,{deduplicateResearch:false,sharedResearch:true});
  const ctx = new Context(), entrypoints = new Map();
  const stats = { active: 0, peak: 0, materialized: 0, disposed: 0, gated: 0, childReads: 0, upstream: {}, prompts: [], waiters: [] };
  let inject = Boolean(failStage);
  const notify = () => {
    for (const waiter of stats.waiters.splice(0)) {
      if (stats.materialized >= waiter.count) waiter.resolve();
      else stats.waiters.push(waiter);
    }
  };
  ctx.provide("systemPrompt", { tools() {}, section() {} });
  ctx.provide("analysisMeter", { begin() {}, bind() {}, async flush() { return {}; } });
  ctx.provide("web", { async search() { assert.fail("Production dedup must collect search through the registered read tool"); } });
  ctx.provide("subagents", {
    getProvider() { return { capabilities: { outputSchema: true } }; },
    async startActivation({ request, signal }) {
      const stage = durable.currentStage;
      durable.providerCalls[stage]++;
      if (inject && stage === failStage) { inject = false; throw new Error("injected offline child infrastructure failure"); }
      assert.ok(stats.active < 8, "the SDK's shared hard child cap must not be exceeded");
      stats.active++; stats.peak = Math.max(stats.peak, stats.active);
      const id = "production-child-" + (++stats.materialized);
      const child = { id, session: { id, events: [], surface: { nodes: [] } } };
      child.ctx = createScope(ctx, child).ctx;
      ctx.agents.enter(child, request.parent);
      ctx.agents.announce(child);
      const prompt = request.prompt.map(block => block.text ?? "").join(" ");
      stats.prompts.push({ stage, prompt });
      if (["plans-v3","opportunity-v4"].includes(durable.state.research_policy?.plan_version) && stage !== "base_research") {
        assert.match(prompt, /"market_facts"/);
        assert.doesNotMatch(prompt, /"plan_votes"|"draft_votes"|"recommendations"/);
      } else {
        assert.match(prompt, /<shared_evidence>/, "the released cached script must actually run");
      }
      assert.match(prompt, /OUTPUT LANGUAGE CONTRACT: Write all generated prose fields/);
      const symbol = prompt.match(/OFFLINE\d{2}/)?.[0] ?? targets[0];
      const controller = new AbortController();
      const childSignal = signal ? AbortSignal.any([signal, controller.signal]) : controller.signal;
      const result = (async () => {
        try {
          // Real registry admission and the policy's trusted worker-label gate
          // run before this synthetic model is permitted to return an answer.
          await ctx.waterfall(scopeTarget(child, child), "agent/pre-step", { agent: child, signal: childSignal, turn: 1, step: 1, messages: [] }, async () => ({ kind: "enter", messages: [] }));
          stats.gated++;
          if (stage === "base_research" && !durable.state.scheduled_slot) {
            const read = await ctx.tools.execute({ callId: "snapshot-" + id, agent: child, name: "investment_market_snapshot", arguments: { symbol }, signal: childSignal });
            assert.equal(read.isError, false, JSON.stringify(read));
            assert.equal(read.value.symbol, symbol);
            stats.childReads++;
          }
          await sleep(holdResults ? 30000 : 2, undefined, { signal: childSignal });
          const structured = output(request.outputSchema, "", symbol);
          if (stage === "base_research") structured.role = prompt.match(/role 字段必须为 (\w+_analyst)/)?.[1];
          return { stopReason: "completed", output: [], structured:durable.respond?.(stage,structured,symbol,prompt)??structured };
        } catch (error) {
          if (childSignal.aborted) return { stopReason: "cancelled", output: [] };
          throw error;
        }
      })();
      let disposed;
      const run = { childId: id, result, dispose() { return disposed ??= (async () => { controller.abort(); await result.catch(() => {}); await child.ctx.fiber.dispose(); stats.active--; stats.disposed++; })(); } };
      notify();
      return run;
    },
  });
  try {
    await ctx.plugin(ToolRuntime); await ctx.plugin(AgentRegistry);
    for (const name of ["investment_market_snapshot", "investment_market_history", "investment_fundamentals", "web_search"]) {
      ctx.tools.register(defineTool({ name, description: "Synthetic offline " + name, parameters: {
        symbol: { type: "string" }, market: { type: "string" }, lookback: { type: "number" }, query: { type: "string" },
      }, output: { schema: { type: "object", additionalProperties: true }, render: (_args, value) => [{ type: "text", text: JSON.stringify(value) }] },
      execute(args) {
        stats.upstream[name] = (stats.upstream[name] ?? 0) + 1;
        if (name === "investment_market_snapshot") return { ok: true, symbol: args.symbol, price: 100, name: "Fixture " + args.symbol, industry: "testing" };
        if (name === "investment_market_history") return { ok: true, symbol: args.symbol, data: [{ date: "2026-01-01", close: 100, volume: 100 }] };
        if (name === "investment_fundamentals") return { ok: true, symbol: args.symbol, records: [], warnings: [] };
        return { sources: [{ url: "https://fixtures.invalid/" + encodeURIComponent(args.query), title: "Synthetic source", snippet: "A synthetic offline fact." }] };
      } }));
    }
    ctx.provide("sandbox", {});
    ctx.provide("sandboxPolicy", { defaultMode: "danger-full-access", resolve: () => ({ mode: "danger-full-access", workspaceRoot: process.cwd() }) });
    ctx.provide("workingDirectory", { ensure: async () => process.cwd() });
    await ctx.plugin(LocalFileSystem, { cwd: process.cwd() });
    await ctx.plugin(LocalSubprocessRuntime); await ctx.plugin(NodePtcRuntime);
    await ctx.plugin(PtcWorkflowEngine, { provider: "synthetic", maxConcurrentAgents, maxTotalAgents: 500, maxItemsPerCall: 4096, syncTimeoutMs: 5000 });
    registerAnalysisWorkflow(ctx, durable.client, (_ctx, name, _description, _schema, execute) => entrypoints.set(name, execute), options);
    // Register the coordinator first, as the actual headless lifecycle does.
    const parent = { id: "production-parent", session: { id: "production-parent", events: [], surface: { nodes: [] } } };
    parent.ctx = createScope(ctx, parent).ctx; ctx.agents.enter(parent); ctx.agents.announce(parent);
    return {
      stats, maxConcurrentAgents,
      run(symbols=targets) { return entrypoints.get("investment_analysis_workflow")({ market: "us", symbols, cycle_id: durable.state.cycle_id, submit: durable.state.submit }, { agent: parent }); },
      async waitForChildren(count) {
        let timeout;
        try {
          await Promise.race([stats.materialized >= count ? Promise.resolve() : new Promise(resolve => stats.waiters.push({ count, resolve })), new Promise((_resolve, reject) => { timeout = setTimeout(() => reject(new Error("Synthetic children did not start")), 10000); })]);
        } finally { clearTimeout(timeout); }
      },
      async dispose() { await ctx.fiber.dispose(); },
    };
  } catch (error) { await ctx.fiber.dispose(); throw error; }
}

function assertReleased(runtime) {
  assert.equal(runtime.stats.active, 0, "all child reservations must be released");
  assert.equal(runtime.stats.disposed, runtime.stats.materialized, "each admitted child must be disposed exactly once");
  assert.ok(runtime.stats.peak <= runtime.maxConcurrentAgents, "runtime concurrency must follow the actual shipped host setting");
}

async function autonomous(task) {
  const keys = ["ATA_AUTONOMOUS_ROUND", "INVESTMENT_CYCLE_ID", "ATA_ROUND_DEADLINE_MS"];
  const previous = Object.fromEntries(keys.map(key => [key, process.env[key]]));
  process.env.ATA_AUTONOMOUS_ROUND = "1";
  delete process.env.INVESTMENT_CYCLE_ID; delete process.env.ATA_ROUND_DEADLINE_MS;
  try { await task(); }
  finally { for (const key of keys) if (previous[key] === undefined) delete process.env[key]; else process.env[key] = previous[key]; }
}

test("scheduled six-arm skill scores once and four neutral deferrals leave the paper sizing to quant", {timeout:60000},()=>autonomous(async()=>{
  const durable=durableRun(), symbol=targets[0];
  const plan={version:"six-us-v1",day:"2026-12-21",symbol,reference:100,stop:97,target:106,vol:.02,
    signals:[{arm:"E",strength:.8,branch:"industry_leader"}]};
  Object.assign(durable.state,{scheduled_slot:true,submit:true,label:"0130",research_policy:{
    entry_policy:plan.version,profile:"neutral",limits:{min_confidence:.6,single_stock_max_pct:8}
  }});
  const orig=durable.client.get, post=durable.client.post, commands=[];
  const retries=[];
  durable.client.get=async path=>{
    if (path.startsWith("/api/screening/")) return {};
    if (path==="/api/config") return {config:{autonomous:{enabled:true,auto_execute:true}}};
    if (path.startsWith("/api/portfolio/")) return {cash:100000,holdings:[{code:"KEPT",shares:10,costPrice:98}],tradeHistory:[]};
    if (path.startsWith("/api/market/snapshot")) return {ok:true,realtime:{time:"2026-12-22 11:00:00",price:100,prev_close:100}};
    if (path.startsWith("/api/market/history")) return {ok:true,data:Array.from({length:21},(_,i)=>({
      date:"2026-12-"+String(i+1).padStart(2,"0"),open:100,low:96,high:103,close:100,volume:1000}))};
    return orig(path);
  };
  durable.client.post=async(path,body)=>{
    if (path.endsWith("/complete")) return {analysis:{...durable.state,status:"completed"}};
    if (body.event==="checkpoint" && body.stage==="screening") durable.state.checkpoints.screening={result:body.result};
    return post(path,body);
  };
  durable.client.issue=async(command,payload)=>{
    commands.push(command);
    if (command==="run_screening") {
      assert.equal(payload.strategy_cycle,durable.state.cycle_id);
      return {screening:{audit:{selection_version:4,quote_health:{blocked:false},research_symbols:[symbol],
        strategy_screen:{version:plan.version},candidates:[{symbol,strategy_entry:plan,research_selected:true,quant_score:75,research_score:72}]}}};
    }
    assert.equal(command,"submit_decisions");
    assert.equal(payload.idempotency_key,durable.state.cycle_id);
    assert.deepEqual(payload.decisions,durable.state.decisions);
    return {status:"fixture",fills:[]};
  };
  durable.respond=(stage,raw,s,prompt)=>{
    if (stage==="base_research") {
      const scores={
        fundamentals_analyst:{growth:8,earnings_quality:6,valuation:null},
        technical_analyst:{trend:7,volume_price:4},
        news_analyst:{events:null},
        sentiment_analyst:{sentiment:2},
      }[raw.role];
      assert.deepEqual(Object.keys(raw.scores),Object.keys(scores));
      assert.match(prompt,/逐项独立评分/);
      assert.ok(prompt.includes(Object.keys(scores)[0]));
      return {...raw,scores,evidence:raw.evidence.map(e=>({...e,id:s+":"+raw.role+":1"}))};
    }
    if (!raw.decisions && !raw.intent) return raw;
    assert.match(prompt,/industry_leader/);
    assert.match(prompt,/小心分析，大胆判断/);
    assert.match(prompt,/probe/);
    assert.match(prompt,/"overall_score":6.25/);
    assert.doesNotMatch(prompt,/逐项独立评分/);
    const sample=raw.decisions?.[0] ?? raw;
    assert.ok("watch_note" in sample && "intent" in sample);
    for (const name of ["action","entry_status","strategy_effect","buy_veto","advisory_only","prerequisite"]) assert.ok(!(name in sample));
    const vote={symbol,intent:"reserve",target_weight:0,confidence:.6,reason:"No change",
      watch_note:"Prefer additional volume",
      evidence_ids:[symbol+":technical_analyst:1"]};
    if (!raw.decisions) return vote;
    const held={...vote,symbol:"KEPT",intent:"hold",evidence_ids:[]};
    if (stage==="portfolio_draft") return {...raw,decisions:[held,vote]};
    if (!prompt.includes("只补答以下缺项")) return {...raw,decisions:[held]};
    retries.push(stage);
    assert.ok(prompt.includes('新候选 ["'+symbol+'"]，原持仓 []'));
    return {...raw,decisions:[vote]};
  };
  const prev=process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE="1";
  const runtime=await harness(durable);
  try {
    const result=await runtime.run([]);
    assert.deepEqual(commands,["run_screening","submit_decisions"]);
    assert.deepEqual(retries,["risk_review","final_decision"]);
    assert.equal(result.decisions.find(r=>r.symbol==="KEPT").action,"HOLD");
    assert.equal(result.warnings.filter(w=>w.includes("retried missing votes")).length,2);
    assert.equal(result.decisions[0].action,"BUY",JSON.stringify(result.decisions[0]));
    assert.deepEqual(result.decisions[0].strategy_entry.arms,["E"]);
    assert.equal(result.decisions[0].buy_consensus.scorecard.overall_score,6.25);
    assert.equal(result.decisions[0].buy_consensus.scorecard.coverage,4);
    assert.equal(result.decisions[0].buy_consensus.intents.final,"reserve");
    assert.match(result.decisions[0].reason,/all roles deferred/);
    assert.equal(durable.archives.final_decision.raw_final_votes[0].action,"WATCH");
  } finally {
    await runtime.dispose();
    if (prev===undefined) delete process.env.ATA_SERVER_MODE; else process.env.ATA_SERVER_MODE=prev;
  }
}));

test("sparse production config + dedup: 8 targets complete preparation and five real PTC stages", { timeout: 60000 }, () => autonomous(async () => {
  const durable = durableRun(), runtime = await harness(durable);
  try {
    const result = await runtime.run();
    assert.equal(result.status, "ready_for_execution");
    assert.equal(result.execution.status, "not_submitted");
    assert.equal(result.decisions.length, targets.length);
    assert.deepEqual(durable.stageStarts, ["data_preparation", ...stages]);
    assert.deepEqual(Object.keys(durable.state.checkpoints), stages);
    assert.equal(runtime.stats.materialized, 70);
    assert.equal(runtime.stats.gated, 70);
    assert.equal(runtime.stats.childReads, targets.length * 4);
    assert.equal(Object.keys(durable.archives.shared_research).length, targets.length);
    for (const tool of ["investment_market_snapshot", "investment_market_history", "investment_fundamentals", "web_search"]) assert.equal(runtime.stats.upstream[tool], targets.length, tool + " must reuse the prefetched evidence");
    assert.ok(durable.state.checkpoints.base_research.evidence_registry.length >= 32);
    assertReleased(runtime);
  } finally { await runtime.dispose(); }
}));

test("production durable retry restores completed roles without repeating their synthetic model calls", { timeout: 60000 }, () => autonomous(async () => {
  const durable = durableRun(), first = await harness(durable, { failStage: "portfolio_draft" });
  try {
    await assert.rejects(first.run(), /injected offline child infrastructure failure/);
    assert.equal(durable.state.status, "failed");
    assert.deepEqual(Object.keys(durable.state.checkpoints), stages.slice(0, 2));
    assertReleased(first);
  } finally { await first.dispose(); }
  const completedCalls = { base_research: durable.providerCalls.base_research, research_debate: durable.providerCalls.research_debate };
  durable.state.status = "running"; // The engine's explicit manual-resume admission.
  const resumed = await harness(durable);
  try {
    const result = await resumed.run();
    assert.equal(result.status, "ready_for_execution");
    assert.equal(result.resumed, true);
    assert.equal(result.decisions.length, targets.length);
    for (const stage of stages.slice(0, 2)) {
      assert.equal(durable.providerCalls[stage], completedCalls[stage]);
      assert.equal(durable.stageStarts.filter(value => value === stage).length, 1);
    }
    assert.equal(resumed.stats.materialized, 6, "only portfolio, risk and final managers must run after recovery");
    assert.deepEqual(Object.keys(durable.state.checkpoints), stages);
    assertReleased(resumed);
  } finally { await resumed.dispose(); }
}));

test("production cancellation stops queued roles, cleans children and preserves cancelled admission", { timeout: 30000 }, () => autonomous(async () => {
  const durable = durableRun(), runtime = await harness(durable, { holdResults: true });
  try {
    const pending = runtime.run();
    await runtime.waitForChildren(runtime.maxConcurrentAgents);
    durable.state.status = "cancelled"; // Same durable status observed by the workflow's polling loop.
    const result = await pending;
    assert.equal(result.status, "cancelled");
    assert.deepEqual(durable.stageStarts, ["data_preparation", "base_research"]);
    assert.equal(Object.keys(durable.state.checkpoints).length, 0);
    assert.ok(runtime.stats.materialized < targets.length * 4, "queued roles must not materialize after cancellation");
    assertReleased(runtime);
  } finally { await runtime.dispose(); }
  const retry = await harness(durable);
  try {
    assert.equal((await retry.run()).status, "cancelled");
    assert.equal(retry.stats.materialized, 0);
    assertReleased(retry);
  } finally { await retry.dispose(); }
}));

test("server: real PTC subprocesses bound concurrent agents and save each stock", {timeout:60000}, () => autonomous(async()=>{
  const durable=durableRun(), symbols=targets.slice(0,4);
  durable.state.scheduled_slot=true;
  durable.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols}};
  const previous=process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE="1";
  try {
    const runtime=await harness(durable);
    try {
      const result=await runtime.run(symbols);
      assert.equal(result.status,"ready_for_execution");
      assert.equal(result.execution.status,"not_submitted");
      assert.deepEqual(Object.keys(durable.archives.stock_progress.debates),symbols);
      assert.equal(runtime.stats.materialized,38);
      assert.ok(runtime.stats.peak<=2);
      assertReleased(runtime);
    } finally { await runtime.dispose(); }
  } finally {
    if (previous===undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE=previous;
  }
}));

test("server: v4 rejects missing history before model calls and archives an isolated paper result",{timeout:60000},()=>autonomous(async()=>{
  const durable=durableRun(), symbols=targets.slice(0,2);
  Object.assign(durable.state,{scheduled_slot:true,label:"close",close_trial:{arm:"roles-v2"},
    research_study:"roles-v2",research_policy:{plan_version:"opportunity-v4"}});
  durable.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols}};
  const runtime=await harness(durable);
  try {
    const result=await runtime.run(symbols);
    assert.equal(result.execution.status,"study_only");
    assert.equal(result.decisions.length,2);
    assert.ok(result.decisions.every(d=>d.action==="WATCH"&&d.screening.reason==="history_unverified"));
    assert.equal(runtime.stats.materialized,0);
    assert.equal(durable.archives.final_decision.policy_version,"opportunity-v4");
    assertReleased(runtime);
  } finally { await runtime.dispose(); }
}));

for (const revision of [3,4]) test("server: v4 revision "+revision+" runs all SDK stages on passed candidates only",{timeout:60000},()=>autonomous(async()=>{
  const durable=durableRun(), symbols=targets.slice(0,2);
  Object.assign(durable.state,{scheduled_slot:true,label:"close",close_trial:{arm:"roles-v2"},
    research_study:"roles-v2",research_policy:{plan_version:"opportunity-v4",plan_revision:revision}});
  durable.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols}};
  durable.state.round_mandate={profile:"neutral",min_cash_reserve_pct:25,max_total_position_pct:75,
    max_position_pct:12,max_order_value_pct:5,max_cycle_turnover_pct:20,max_daily_trades:6,max_orders_per_cycle:3};
  durable.respond=(stage,raw,symbol,prompt)=>{
    const id=symbol+":technical_analyst:1";
    assert.match(prompt,/利多和利空采用相同的证据门槛/);
    if (stage==="base_research") {
      assert.match(prompt,/不得将不宜入场倒推为看空/);
      return {...raw,direction_grade:5,quality_grade:5};
    }
    if ("side" in raw) return {...raw,side:prompt.includes("你是bull")?"bull":"bear",evidence_ids:[id]};
    if ("plans" in raw) return {...raw,plans:[{plan_id:"repair",target_ref:"high20",stop_ref:"low5",
      first_resistance_ref:"prev_high",target_basis:"prior high",stop_basis:"structural",
      invalidation:"below support",breakout_case:"volume",readiness:"now",prerequisite:"",
      evidence_ids:[id],watch_ref:"",watch_direction:"none",watch_expiry_days:0,
      debate_grade:5,counter_evidence_ids:[id]}]};
    if ("role" in raw) return {...raw,assessment:"private-risk-view"};
    if (revision===4) {
      assert.match(prompt,/不假定初步动作/);
      assert.doesNotMatch(prompt,/private-risk-view|independent judgment|"debate_grade":5|"readiness":"now"/);
      assert.match(prompt,/stop_scenario/);
    }
    const risk=stage==="risk_review";
    const vote={plan_id:"repair",entry_status:risk?"reserve":"support",reason:"independent judgment",
      confidence:.41,evidence_ids:[id],...(risk?{permission:"allow_probe",weight_cap:.035,fill_cap:101}:
        {target_weight:.07,max_buy_price:101})};
    const d={symbol,reason:"synthetic",confidence:.41,action:risk?"WATCH":"BUY",target_weight:risk?0:.07,
      evidence_ids:[id],preferred_plan:"repair",plan_votes:[vote]};
    return "decisions" in raw?{...raw,decisions:[d]}:d;
  };
  const orig=durable.client.get;
  durable.client.get=async path=>{
    if (path.startsWith("/api/portfolio/")) return {cash:100000,holdings:[],tradeHistory:[]};
    if (path.startsWith("/api/market/")&&path.includes(symbols[0])) {
      if (path.includes("snapshot")) return {ok:true,realtime:{time:"2026-12-23 14:31:00",price:100,prev_close:101,open:99}};
      return {ok:true,data:Array.from({length:21},(_,i)=>({date:"2026-12-"+String(i+1).padStart(2,"0"),
        open:100,low:96,high:i===2?111:102,close:101,volume:1000}))};
    }
    return orig(path);
  };
  const prev=process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE="1";
  const runtime=await harness(durable);
  try {
    const result=await runtime.run(symbols);
    assert.equal(result.execution.status,"study_only");
    assert.deepEqual(Object.keys(durable.archives.stock_progress.debates),[symbols[0]]);
    assert.equal(result.decisions.length,2);
    assert.equal(runtime.stats.materialized,14);
    assert.ok(runtime.stats.prompts.some(p=>p.prompt.includes("allow_probe")));
    const [trial,filtered]=result.decisions;
    assert.equal(trial.action,"BUY",JSON.stringify(trial.buy_consensus));
    assert.equal(trial.buy_consensus.votes,3);
    assert.equal(trial.target_weight,.02);
    if (revision===4) assert.equal(trial.entry_review.stop_scenario.weight,.02);
    assert.equal(filtered.action,"WATCH");
    assertReleased(runtime);
  } finally {
    await runtime.dispose();
    if (prev===undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE=prev;
  }
}));

test("server: matched hypotheses run inside the SDK and never submit a closing study", {timeout:60000}, () => autonomous(async()=>{
  const durable=durableRun(), symbols=targets.slice(0,2);
  Object.assign(durable.state,{scheduled_slot:true,label:"close",close_trial:{arm:"roles-v2"},
    research_study:"roles-v2",research_policy:{plan_version:"plans-v3"}});
  durable.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols}};
  const previous=process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE="1";
  try {
    const runtime=await harness(durable);
    try {
      const result=await runtime.run(symbols);
      assert.equal(result.execution.status,"study_only");
      assert.ok(result.decisions.every(d=>d.action==="WATCH"));
      assert.equal(durable.archives.final_decision.policy_version,"plans-v3");
      assert.deepEqual(Object.keys(durable.archives.stock_progress.debates),symbols);
      assert.equal(runtime.stats.materialized,22);
      assert.ok(runtime.stats.peak<=2);
      assertReleased(runtime);
    } finally { await runtime.dispose(); }
  } finally {
    if (previous===undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE=previous;
  }
}));
