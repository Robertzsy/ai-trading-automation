import { test } from "node:test";
import { entryContext, entryReview, reviewHoldings } from "../../dsh-investment-tools/lib/round-review.js";
import assert from "node:assert/strict";
import { registerAnalysisWorkflow, validBaseResearch, reviewDecisions } from "../../dsh-investment-tools/lib/analysis-workflow.js";

// Exercise the real executor without model calls, keeping both the raw archive
// and compact checkpoint payloads visible at the engine boundary.
const debateRow = symbol => ({ symbol, sides: [{}, {}], manager: {}, trader: { symbol, action: "HOLD" } });
const roles = ["technical_analyst", "fundamentals_analyst", "news_analyst", "sentiment_analyst"];
const baseRow = (symbol, count = 4, summary = "fixture evidence") => ({
  symbol, analyses: roles.slice(0, count).map(role => ({ symbol, role, summary, evidence: [{ id: "e1", claim: summary }] })),
});

function pipeline({ sharedResearch=false, portfolio, mandate = {}, failAt, quotaAt, symbols = ["AAPL"], initialStatus = "running", onStart, cancelAfterCheckpoint, loseCheckpointReply, loseReadyReply, failCleanup, failFlush, submit=false, loseSubmitReply, autoExecute=true, catchUp=false } = {}) {
  const tools = new Map(), archives = {}, calls = [], started = [], disposed = [];
  const state = { cycle_id: "execution-test", market:"us", submit, catch_up:catchUp, status: initialStatus, checkpoints: {} };
  const longText = "研究证据".repeat(1000);
  const values = {
    base_research: symbols.map(symbol => baseRow(symbol, 4, longText)),
    portfolio_draft: { summary: "draft", decisions:[] },
    risk_review: { views:[{},{},{}], manager:{decisions:[]} },
    final_decision: { summary: "final", decisions: [] },
  };
  const ctx = {
    on() {},
    get(name) {
      if (name === "analysisMeter") return {
        begin() {}, bind() {},
        hasInsufficientBalance: (_cycleId, stage) => stage === quotaAt && started.some(row => row.stage === stage),
        async flush() { if (failFlush) throw new Error("auxiliary delivery failed"); return {}; },
      };
    },
    workflowEngine: {
      start(options) {
        const stage = options.meta.name.replace("investment-", "").replaceAll("-", "_");
        started.push({ stage, signal: options.signal });
        const result = onStart?.(stage, options.signal, state, options.args) ?? Promise.resolve(
          stage === failAt ? { stopReason: "error", error: "synthetic stage failure" } : {
            stopReason: "completed", value: stage === "research_debate" ? options.args.research.map(row => debateRow(row.symbol)) : values[stage], agentsStarted: 1,
          },
        );
        return { id: stage, result, async dispose() { disposed.push(stage); if (failCleanup) throw new Error("cleanup failed"); } };
      },
    },
  };
  const client = {
    async get(path) {
      if (portfolio && path === "/api/portfolio/us") return portfolio;
      if (path === "/api/config") return { config: {autonomous:{enabled:true, auto_execute:autoExecute, trade_on_catch_up:false}} };
      if (path === "/api/mandate") return { mandate };
      if (path.startsWith("/api/analysis/run?")) return { ok: true, analysis: structuredClone(state) };
      if (path.startsWith("/api/analysis/evidence?")) return { ok: true, evidence: archives[new URLSearchParams(path.split("?")[1]).get("stage")] ?? null };
      return {};
    },
    async post(path, body) {
      calls.push({ path, body: structuredClone(body) });
      if (path.endsWith("/archive")) Object.assign(archives, structuredClone(body.stages));
      if (path.endsWith("/checkpoint")) Object.assign(archives, structuredClone(body.archives));
      if ((path.endsWith("/update") || path.endsWith("/checkpoint")) && state.status !== "cancelled") {
        if (path.endsWith("/checkpoint")) body.event = "checkpoint";
        if (body.event === "checkpoint") {
          state.checkpoints[body.stage] = { result: body.result };
          if (body.stage === cancelAfterCheckpoint) state.status = "cancelled";
        }
        if (body.event === "execution_ready") { state.status = "ready_for_execution"; state.decisions=body.decisions; }
      }
      if (path.endsWith("/fail") && state.status !== "cancelled") state.status = "failed";
      if (path.endsWith("/checkpoint") && loseCheckpointReply) {
        loseCheckpointReply = false;
        throw new Error("fetch failed after durable save");
      }
      if (body.event === "execution_ready" && loseReadyReply) { loseReadyReply = false; throw new Error("fetch failed after ready save"); }
      return { ok: true, archive_dir:"mock", analysis: structuredClone(state) };
    },
    async issue(command, body) {
      calls.push({path:command,body});state.status="completed";state.execution={fills:[{status:"synthetic-receipt"}]};
      if(loseSubmitReply)throw new Error("lost submission receipt");
      return state.execution;
    },
  };
  registerAnalysisWorkflow(ctx, client, (_ctx, name, _description, _schema, execute) => tools.set(name, execute), {sharedResearch});
  return {
    archives, calls, started, disposed, state, longText,
    execute: (exec = { agent: {} }) => tools.get("investment_analysis_workflow")({ market: "us", symbols, cycle_id: state.cycle_id, submit }, exec),
    status: () => tools.get("investment_analysis_status")({ cycle_id: state.cycle_id }),
  };
}

async function headless(body) {
  const previous = process.env.ATA_AUTONOMOUS_ROUND;
  process.env.ATA_AUTONOMOUS_ROUND = "1";
  try { return await body(); }
  finally {
    if (previous === undefined) delete process.env.ATA_AUTONOMOUS_ROUND;
    else process.env.ATA_AUTONOMOUS_ROUND = previous;
  }
}

const exitRow = {symbol:"MOD", action:"SELL", confidence:.75, target_weight:0, reason:"Thesis invalidated."};
const quote = {price:98, time:"2026-12-18 11:30:00", fresh:true};

test("holding reviews require three explicit votes and fresh data; rejected exits remain visible", () => {
  const vote = (row, rt=quote) => reviewHoldings([{symbol:"MOD",shares:23,...rt}],
    {decisions:[row]}, {manager:{decisions:[exitRow]}}, [exitRow], .6)[0];
  assert.equal(vote(exitRow).action, "SELL");
  assert.equal(vote({...exitRow,target_weight:.02}).target_weight, .02);
  for (const change of [{action:"BUY"},{action:"HOLD"},{confidence:.59},{advisory_only:true},{target_weight:-.1}]) {
    const row = vote({...exitRow,...change});
    assert.equal(row.action, "HOLD");
    assert.match(row.reason,/待重新复核/);
  }
  assert.equal(vote(exitRow,{...quote,fresh:false}).action,"HOLD");
});

for (const includeNew of [true,false]) {
  test("scheduled holding exit reaches final decisions with "+(includeNew?"fresh research":"no new picks"), () => headless(async () => {
    const symbols = includeNew ? ["AAPL"] : [];
    const run = pipeline({ symbols:[], portfolio:{holdings:[{code:"MOD",shares:23,cost:102}]},
      onStart(stage,signal,state,args) {
        if (stage === "base_research") return {stopReason:"completed",value:[baseRow("AAPL")]};
        if (stage === "research_debate") return {stopReason:"completed",value:[debateRow("AAPL")]};
        assert.deepEqual(args.holdingReview.positions.map(x => x.symbol),["MOD"]);
        const decisions = [exitRow,{...exitRow,symbol:"UNKNOWN"},...(includeNew?[{symbol:"AAPL",action:"WATCH"}]:[])];
        return {stopReason:"completed",value:stage==="risk_review"?{views:[{},{},{}],manager:{decisions}}:{decisions}};
      }});
    run.state.scheduled_slot=true;
    run.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols,scored_count:58,
      holding_reviews:{MOD:quote}}};
    const result = await run.execute();
    assert.deepEqual(result.decisions.map(x=>x.symbol),["MOD",...symbols]);
    assert.equal(result.decisions[0].action,"SELL");
    assert.equal(run.started.length,includeNew?5:3);
  }));
}

test("entry re-evaluates the prior plan using the timestamped quote, never promotes WATCH", () => {
  const quote = {time:"2026-12-18 11:00:00",price:100};
  const packet = {symbol:"X",snapshot:{realtime:quote},history:{data:[10,11,14,15,16,17,18].map(d=>({
    date:"2026-12-"+d,high:d===18?300:110,low:95}))}};
  const context = entryContext("X",packet,{previous_review:{watch:{upside_target:115,downside_stop:95}},recheck_reason:"watch_crossed"});
  assert.equal(context.prior_reward_risk,3);
  assert.equal(context.windows[0].high,110);
  assert.equal(context.prior_entry_ceiling,103);
  const valid = {symbol:"X",action:"BUY",max_buy_price:103,downside_stop:95};
  assert.equal(entryReview(valid,context).action,"BUY");
  assert.equal(entryReview({...valid,action:"WATCH"},context).action,"WATCH");
  for(const price of [104,95,null]) assert.equal(entryReview(valid,{...context,price}).action,"WATCH");
});

test("executor archives raw stage evidence while checkpointing compact values", () => headless(async () => {
  const run = pipeline();
  const result = await run.execute();
  assert.equal(result.status, "ready_for_execution");
  assert.equal(run.archives.base_research[0].analyses[0].summary, run.longText);
  assert.equal(run.archives.base_research[0].analyses[0].evidence[0].claim, run.longText);
  assert.equal(run.state.checkpoints.base_research.result[0].analyses[0].summary.length, 1601);
  assert.equal(Object.keys(run.archives).length, 5);
}));

test("incomplete stocks continue using their own evidence and have graded observation confidence", () => headless(async () => {
  const complete = ["BE", "STX", "APP", "SN", "TSLA"];
  const symbols = [...complete, "CRWV", "DELL", "PANW"];
  const counts = [4, 4, 4, 4, 4, 3, 2, 1];
  const draft = symbol => ({ symbol, action: "BUY", target_weight: .1, confidence: .8, reason: "fixture", evidence_ids: ["e1"] });
  const run = pipeline({ symbols, onStart(stage, _signal, _state, args) {
    if (stage === "base_research") return { stopReason: "completed", value: symbols.map((symbol, index) => baseRow(symbol, counts[index])) };
    if (stage === "research_debate") {
      assert.deepEqual(args.research.map(row => row.symbol), symbols);
      assert.deepEqual(args.research.map(row => row.analyses.length), counts);
      return { stopReason: "completed", value: symbols.map(symbol => ({ ...debateRow(symbol), trader: draft(symbol) })) };
    }
    if (stage === "portfolio_draft") {
      assert.deepEqual(args.recommendations.slice(-3).map(({ action, confidence, target_weight }) => [action, confidence, target_weight]),
        [["WATCH", .4, 0], ["WATCH", .2, 0], ["WATCH", .1, 0]]);
    }
    if (stage === "final_decision") return { stopReason: "completed", value: { summary: "fixture", decisions: symbols.map(draft) } };
  } });
  const result = await run.execute();
  assert.equal(result.status, "ready_for_execution");
  assert.equal(result.base_research_success_ratio, 5 / 8);
  assert.deepEqual(result.decisions.slice(0, 5).map(row => row.symbol), complete);
  assert.deepEqual(result.decisions.slice(-3).map(({ symbol, action, confidence, target_weight }) => [symbol, action, confidence, target_weight]),
    [["CRWV", "WATCH", .4, 0], ["DELL", "WATCH", .2, 0], ["PANW", "WATCH", .1, 0]]);
  assert.match(result.warnings[0], /CRWV.*3\/4.*情绪分析.*50%/);
  assert.match(result.warnings[2], /PANW.*1\/4.*12\.5%/);
  assert.equal(run.calls.some(call => call.path === "submit_decisions"), false);
}));

test("a stock missing from a saved checkpoint is kept on watch and other stocks resume", () => headless(async () => {
  const run = pipeline({ symbols: ["BE", "DELL"] });
  run.archives.base_research = [baseRow("BE")];
  run.state.checkpoints.base_research = { result: run.archives.base_research };
  const result = await run.execute();
  assert.equal(result.status, "ready_for_execution");
  assert.equal(run.started.some(row => row.stage === "base_research"), false);
  assert.deepEqual(run.archives.research_debate.map(row => row.symbol), ["BE"]);
  const watch = result.decisions.find(row => row.symbol === "DELL");
  assert.equal(watch.action, "WATCH");
  assert.equal(watch.confidence, 0);
  assert.deepEqual(watch.evidence_ids, []);
}));

test("a round with only partial evidence can finish with observations", () => headless(async () => {
  const symbols = ["DELL", "CRWV"];
  const run = pipeline({ symbols, onStart(stage) {
    if (stage === "base_research") return { stopReason: "completed", value: [baseRow("DELL", 2), baseRow("CRWV", 1)] };
  } });
  const result = await run.execute();
  assert.equal(result.status, "ready_for_execution");
  assert.equal(result.base_research_success_ratio, 0);
  assert.deepEqual(run.archives.research_debate.map(row => row.symbol), symbols);
  assert.deepEqual(result.decisions.map(row => row.action), ["WATCH", "WATCH"]);
}));

test("when every stock lacks evidence the failure record preserves all observations", () => headless(async () => {
  const run = pipeline({ symbols: ["DELL", "CRWV"], onStart: () => ({ stopReason: "completed", value: [] }) });
  await assert.rejects(run.execute(), /没有可用的基础研究结果/);
  assert.deepEqual(run.started.map(row => row.stage), ["base_research"]);
  const warnings = run.calls.find(call => call.path.endsWith("/fail")).body.warnings;
  assert.match(warnings[0], /DELL.*0\/4.*0%.*观察/);
  assert.match(warnings[1], /CRWV.*0\/4.*观察/);
}));

test("completed research remains archived when a later stage fails", () => headless(async () => {
  const run = pipeline({ failAt: "risk_review" });
  await assert.rejects(run.execute(), /synthetic stage failure/);
  assert.equal(run.state.status, "failed");
  assert.equal(run.archives.base_research[0].analyses[0].summary, run.longText);
  assert.deepEqual(Object.keys(run.archives), ["base_research", "research_debate", "portfolio_draft"]);
}));

test("a provider balance failure is recorded with a resumable diagnosis", () => headless(async () => {
  const run = pipeline({ failAt: "portfolio_draft", quotaAt: "portfolio_draft" });
  await assert.rejects(run.execute(), /模型 API 余额不足/);
  assert.equal(run.state.status, "failed");
  assert.deepEqual(Object.keys(run.archives), ["base_research", "research_debate"]);
  const failure = run.calls.find(call => call.path.endsWith("/fail"));
  assert.match(failure.body.error, /已保存完成的阶段/);
}));

test("an incomplete debate retries just its missing stock and keeps the other result", () => headless(async () => {
  const attempts = [];
  const run = pipeline({
    symbols: ["AAPL", "DIS"],
    onStart(stage, _signal, _state, args) {
      if (stage !== "research_debate") return;
      attempts.push(args.research.map(row => row.symbol));
      const row = attempts.length === 1 ? debateRow("AAPL") : debateRow("DIS");
      return Promise.resolve({ stopReason: "completed", value: [row], agentsStarted: 4 });
    },
  });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.deepEqual(attempts, [["AAPL", "DIS"], ["DIS"]]);
  assert.deepEqual(run.archives.research_debate, [debateRow("AAPL"), debateRow("DIS")]);
}));

test("an incomplete debate with a provider balance failure does not retry", () => headless(async () => {
  const run = pipeline({
    symbols: ["AAPL", "DIS"],
    quotaAt: "research_debate",
    onStart(stage) {
      if (stage === "research_debate") {
        return Promise.resolve({ stopReason: "completed", value: [debateRow("AAPL")], agentsStarted: 4 });
      }
    },
  });
  await assert.rejects(run.execute(), /模型 API 余额不足/);
  assert.equal(run.started.filter(row => row.stage === "research_debate").length, 1);
  assert(!run.archives.research_debate);
}));

test("a dropped base pipeline row is a failed stock, including a missing holding", () => {
  const result=validBaseResearch([],4,1,true,["AAPL"]);
  assert.deepEqual(result.failed,["AAPL"]);assert.deepEqual(result.good,[]);
});

test("legacy incomplete checkpoints stop recovery before a later manager starts", () => headless(async () => {
  const run=pipeline();
  run.archives.risk_review={views:[{},{}],manager:null};
  run.state.checkpoints.risk_review={result:run.archives.risk_review};
  await assert.rejects(run.execute(),/阶段必要角色结果不完整/);
  assert.equal(run.state.status,"failed");
  assert.equal(run.started.some(row=>row.stage==="final_decision"),false);
}));

test("lost checkpoint reply retries persistence without rerunning completed research", () => headless(async () => {
  const run = pipeline({ loseCheckpointReply: true });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.equal(run.started.length, 5);
  assert.equal(run.calls.filter(call => call.path.endsWith("/checkpoint") && call.body.stage === "base_research").length, 2);
  assert.equal(run.archives.base_research[0].analyses[0].summary, run.longText);
}));

test("repeated calls in a failed background session never restart the stage", () => headless(async () => {
  const run = pipeline({ failAt: "base_research" });
  await assert.rejects(run.execute(), /synthetic stage failure/);
  await assert.rejects(run.execute(), /synthetic stage failure/);
  assert.equal(run.started.length, 1);
}));

test("a persisted failed round is replayed without redoing paid work", () => headless(async () => {
  const run = pipeline({ initialStatus: "failed" });
  assert.equal((await run.execute()).status, "failed");
  assert.equal(run.started.length, 0);
}));

test("already-ready analysis is replayed without restarting any models", () => headless(async () => {
  const run = pipeline({ initialStatus: "ready_for_execution" });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.equal(run.started.length, 0);
}));

test("lost final-ready acknowledgement never converts finished analysis to failed", () => headless(async () => {
  const run = pipeline({ loseReadyReply: true });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.equal(run.state.status, "ready_for_execution");
  assert.equal(run.started.length, 5);
}));

test("cleanup failure after a saved stage does not break the research chain", () => headless(async () => {
  const run = pipeline({ failCleanup: true });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.equal(run.started.length, 5);
}));

test("cleanup failure never hides the original stage failure", () => headless(async () => {
  const run = pipeline({ failAt: "research_debate", failCleanup: true });
  await assert.rejects(run.execute(), /synthetic stage failure/);
  assert.equal(run.started.length, 2);
}));

test("auxiliary flush failure does not override a completed result", () => headless(async () => {
  const run = pipeline({ failFlush: true });
  assert.equal((await run.execute()).status, "ready_for_execution");
  assert.equal(run.state.status, "ready_for_execution");
}));

test("lost submission receipt replays durable completion and never submits twice",()=>headless(async()=>{
  const run=pipeline({submit:true,loseSubmitReply:true});
  assert.equal((await run.execute()).status,"completed");
  assert.equal((await run.execute()).status,"completed");
  assert.equal(run.calls.filter(row=>row.path==="submit_decisions").length,1);
  assert.equal(run.started.length,5);
}));

test("approved autonomous ready run submits stored decisions without research",()=>headless(async()=>{
  const run=pipeline({initialStatus:"ready_for_execution",submit:true});
  run.state.decisions=[];
  assert.equal((await run.execute()).status,"completed");
  assert.equal(run.started.length,0);
  assert.equal(run.calls.filter(row=>row.path==="submit_decisions").length,1);
}));

test("automatic execution disabled after research preserves ready decisions",()=>headless(async()=>{
  for (const options of [{autoExecute:false},{catchUp:true}]) {
    const run=pipeline({initialStatus:"ready_for_execution",submit:true,...options});
    run.state.decisions=[];
    assert.equal((await run.execute()).status,"ready_for_execution");
    assert.equal(run.calls.filter(row=>row.path==="submit_decisions").length,0);
  }
}));

test("stopping an active stage aborts its children and admits no later stages", { timeout: 5000 }, () => headless(async () => {
  const run = pipeline({ onStart(_stage, signal, state) {
    state.status = "cancelled";
    return new Promise((resolve) => {
      const timer = setTimeout(() => resolve({ stopReason: "error", error: "cancellation was not delivered" }), 3000);
      signal.addEventListener("abort", () => { clearTimeout(timer); resolve({ stopReason: "cancelled" }); }, { once: true });
    });
  } });
  const result = await run.execute();
  assert.equal(result.status, "cancelled");
  assert.equal(result.done, true);
  assert.equal(run.started.length, 1);
  assert.equal(run.started[0].signal.aborted, true);
  assert.deepEqual(run.disposed, ["base_research"]);
  assert.equal(run.calls.some(({ path }) => path.endsWith("/fail")), false);
}));

test("cancellation between stages prevents the next stage from starting", () => headless(async () => {
  const run = pipeline({ cancelAfterCheckpoint: "base_research" });
  const result = await run.execute();
  assert.equal(result.status, "cancelled");
  assert.equal(run.started.length, 1);
  assert.equal(run.archives.base_research[0].analyses[0].summary, run.longText);
}));

test("a cancelled run is replayed without starting research and its poller is done", () => headless(async () => {
  const run = pipeline({ initialStatus: "cancelled" });
  assert.equal((await run.execute()).status, "cancelled");
  assert.equal(run.started.length, 0);
  assert.equal((await run.status()).done, true);
}));

test("the caller abort signal still reaches the workflow stage", () => headless(async () => {
  const controller = new AbortController();
  const run = pipeline({ onStart(_stage, signal) {
    return new Promise((resolve) => {
      signal.addEventListener("abort", () => resolve({ stopReason: "cancelled" }), { once: true });
      controller.abort(new Error("caller stopped"));
    });
  } });
  await assert.rejects(run.execute({ agent: {}, signal: controller.signal }), /caller stopped/);
  assert.equal(run.started.length, 1);
  assert.deepEqual(run.disposed, ["base_research"]);
}));

test("cash never promotes a decision and buy review only narrows risk", () => {
  const row = {symbol:"V", action:"BUY", confidence:.8, target_weight:.1, evidence_ids:["V1"],
    upside_target:118, downside_stop:90, max_buy_price:100, expected_return_20d:.03};
  const stock = baseRow("V");
  stock.analyses[0].evidence = [{id:"V1",claim:"dated quote",source:"quote"}];
  const run = (final, earlier=row) => reviewDecisions([final], [stock], [earlier],
    {decisions:[row]}, {manager:{decisions:[{...row,target_weight:.03}]}}, {min_confidence:.6})[0];
  for (const action of ["WATCH","HOLD","SELL"]) assert.equal(run({...row,action}).action,action);
  assert.equal(run(row).target_weight,.03);
  assert.equal(run(row).max_buy_price,100);
  for (const bad of [{action:"SELL"},{confidence:.5},{forced_deployment:true},{upside_target:111}])
    assert.equal(run(row,{...row,...bad}).action,"WATCH");
  assert.equal(run({...row,evidence_ids:["invented"]}).action,"WATCH");
});

const neutral = {profile:"neutral", three_vote_size_pct:25, min_confidence:.6, max_order_value_pct:5, max_position_pct:12};
const buy = {symbol:"TEST", action:"BUY", confidence:.81, target_weight:.10, evidence_ids:["E1"],
  max_buy_price:100, downside_stop:90, upside_target:118, expected_return_20d:.03, reason:"approved"};
const abstain = {symbol:"TEST", action:"WATCH", buy_veto:false, confidence:.45, target_weight:0,
  evidence_ids:[], reason:"mild preference to wait"};
const researchStock = baseRow("TEST");
researchStock.analyses[0].evidence = [{id:"E1",claim:"dated quote",source:"quote"}];
function reviewVotes([trader, draft, risk, final], mandate = neutral, stock = researchStock) {
  const list = row => [row].flat().filter(Boolean);
  return reviewDecisions(list(final),[stock],list(trader),{decisions:list(draft)},
    {manager:{decisions:list(risk)}},mandate)[0];
}

test("a three-vote probe scales the lowest approved target once, after preset caps", () => {
  for (const [profile, share, cap, expected] of [
    ["conservative",10,3,.003], ["neutral",25,5,.0125], ["aggressive",40,8,.032],
  ]) {
    const mandate = {...neutral, profile, three_vote_size_pct:share, max_order_value_pct:cap};
    for (const i of [0,1,3]) {
      const chain = [buy,buy,buy,buy];
      chain[i] = {...abstain, action:i === 1 ? "HOLD" : "WATCH"};
      const result = reviewVotes(chain,mandate);
      assert.equal(result.action,"BUY");
      assert.equal(result.target_weight,expected);
      assert.equal(result.buy_consensus.size_pct,share);
      assert.equal(result.buy_consensus.votes,3);
      assert.equal(result.buy_consensus.budget_weight,cap/100);
      assert.equal(result.confidence,buy.confidence);
      assert.match(result.reason,/3\/4.*approved/);
      assert.deepEqual(result.evidence_ids,["E1"]);
    }
    const normal = reviewVotes([buy,buy,{...buy,target_weight:.06},buy],mandate);
    assert.equal(normal.target_weight,.06);
    assert.equal(normal.buy_consensus.size_pct,100);
    assert.match(normal.reason,/4\/4/);
  }
  const small = reviewVotes([buy,abstain,{...buy,target_weight:.02,confidence:.7},buy]);
  assert.equal(small.target_weight,.005);
  assert.equal(small.confidence,.7);
  assert.equal(reviewVotes([buy,abstain,buy,buy],{...neutral,max_position_pct:2}).target_weight,.005);
});

test("split votes never bypass vetoes, price conditions, missing votes, evidence or confidence", () => {
  for (const row of [null,[buy,buy],{...abstain,action:"SELL"},{...abstain,buy_veto:true},
    {...abstain,buy_veto:undefined},{...abstain,watch_trigger:95},{...abstain,watch_expiry_days:2},
    {...abstain,advisory_only:true},{...abstain,action:"invalid"},{...abstain,expected_return_20d:-.01}]) {
    assert.equal(reviewVotes([buy,row,buy,buy]).action,"WATCH");
  }
  for (const row of [{...buy,confidence:.59},{...buy,advisory_only:true},{...buy,forced_deployment:true},
    {...buy,target_weight:0},{...buy,upside_target:114},{...buy,buy_veto:true},{...buy,evidence_ids:["bogus"]}]) {
    assert.equal(reviewVotes([buy,abstain,buy,row]).action,"WATCH");
  }
  for (const policy of [{}, {...neutral,profile:"invalid"}, {...neutral,max_order_value_pct:0},
    {...neutral,three_vote_size_pct:100}, {...neutral,three_vote_size_pct:undefined}]) {
    assert.equal(reviewVotes([buy,abstain,buy,buy],policy).action,"WATCH");
  }
  assert.match(reviewVotes([buy,buy,abstain,buy]).reason,/风险经理未批准/);
  const missingStop = {...buy, downside_stop:undefined};
  assert.equal(reviewVotes([missingStop,missingStop,missingStop,{...abstain,downside_stop:90}]).action,"WATCH");
  assert.equal(reviewVotes([buy,buy,buy,{...abstain,action:"SELL"}]).action,"SELL");
  assert.equal(reviewVotes([buy,buy,buy,{...abstain,buy_veto:true}]).action,"WATCH");
  assert.equal(reviewVotes([abstain,abstain,buy,buy]).action,"WATCH");
  assert.equal(reviewVotes([buy,buy,{...buy,evidence_ids:[]},abstain]).action,"WATCH");
  assert.equal(reviewVotes([buy,abstain,buy,buy],neutral,baseRow("TEST",3)).action,"WATCH");
  const decision = reviewVotes([buy,abstain,{...buy,max_buy_price:99},buy]);
  assert.equal(decision.max_buy_price,99);
  for (const price of [undefined,100,90]) {
    const result = entryReview(decision,{price});
    assert.equal(result.action,"WATCH");
    assert.equal(result.target_weight,0);
    assert.equal(result.buy_consensus.votes,3);
  }
});

test("the four opinions reach the paper workflow and resume retains the saved target", () => headless(async () => {
  const run = pipeline({symbols:["TEST"], mandate:neutral, submit:true, autoExecute:false,
    onStart(stage,signal,state,args) {
      if (stage !== "base_research") assert.match(args.voteInstructions,/25%/);
      if (stage === "final_decision") assert.deepEqual(args.draftVotes,[abstain]);
      return {stopReason:"completed", value:{
        base_research:[researchStock],
        research_debate:[{...debateRow("TEST"), trader:buy}],
        portfolio_draft:{decisions:[abstain]},
        risk_review:{views:[{},{},{}], manager:{decisions:[buy]}},
        final_decision:{decisions:[buy]},
      }[stage]};
    }});
  const result = await run.execute();
  assert.equal(result.status,"ready_for_execution");
  const decision = result.decisions[0];
  assert.equal(decision.target_weight,.0125);
  assert.deepEqual(decision.buy_consensus.actions,{trader:"BUY",draft:"WATCH",risk:"BUY",final:"BUY"});
  assert.equal(run.archives.final_decision.decisions[0].target_weight,.0125);
  const readyAt = run.calls.findIndex(c => c.body.event === "execution_ready");
  assert.ok(readyAt > 0 && run.calls.findIndex(c => c.path.endsWith("/archive") && c.body.stages.final_decision) > readyAt);
  assert.equal(run.calls.find(c => c.path.endsWith("/checkpoint") && c.body.stage === "final_decision")
    .body.archives.final_decision.decisions[0].target_weight,.10);
  const again = await run.execute();
  assert.equal(again.decisions[0].target_weight,.0125);
  assert.equal(run.started.length,5);
  assert.equal(run.calls.some(c => c.path === "submit_decisions"),false);
}));

test("a repeatedly dropped debate stays on watch without losing completed peers", () => headless(async () => {
  const run = pipeline({symbols:["AAPL","DIS"], onStart(stage, signal, state, args) {
    if (stage === "research_debate") return Promise.resolve({stopReason:"completed",
      value:args.research.length > 1 ? [debateRow("AAPL")] : [], agentsStarted:1});
  }});
  const result = await run.execute();
  assert.equal(result.status,"ready_for_execution");
  assert.equal(result.decisions.find(row=>row.symbol==="DIS").action,"WATCH");
  assert.ok(run.archives.risk_review.manager);
}));

test("server limits a four-stock round to one symbol at a time and keeps global risk mandatory", () => headless(async () => {
  const previous = process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE = "1";
  try {
    const symbols = ["AA", "BB", "CC", "DD"], batches = [];
    const run = pipeline({symbols,onStart(stage,signal,state,args) {
      if (stage === "base_research") {
        batches.push(args.symbols);
        return Promise.resolve({stopReason:"completed",value:args.symbols.map(s=>baseRow(s)),agentsStarted:8});
      }
      if (stage === "research_debate") batches.push(args.research.map(row=>row.symbol));
      if (stage === "risk_review") {
        assert.equal(args.recommendations.length,4);
        return Promise.resolve({stopReason:"completed",value:{views:[{}],manager:{decisions:[]}}});
      }
    }});
    await assert.rejects(run.execute(), /risk_review/);
    assert.deepEqual(batches, [...symbols,...symbols].map(s=>[s]));
    assert.equal(run.state.status,"failed");
    assert.equal(run.started.some(row=>row.stage==="final_decision"),false);
  } finally {
    if(previous === undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE = previous;
  }
}));

test("scheduled final with no decisions is retryable without redoing research", () => headless(async () => {
  const run = pipeline({submit:true});
  run.state.scheduled_slot = true;
  await assert.rejects(run.execute(), /final_decision/);
  assert.equal(run.state.status, "failed");
  assert.equal(run.state.checkpoints.final_decision, undefined);
  assert.equal(run.calls.some(x => x.path === "submit_decisions"), false);
  const second = pipeline({submit:true, onStart(stage) {
    assert.equal(stage, "final_decision");
    return {stopReason:"completed", value:{decisions:[{symbol:"AAPL",action:"HOLD"}]}};
  }});
  Object.assign(second.state, run.state, {status:"running"});
  Object.assign(second.archives, run.archives);
  await second.execute();
  assert.equal(second.state.decisions[0].action, "HOLD");
  assert.equal(second.calls.filter(x => x.path === "submit_decisions").length, 1);
}));

test("scheduled empty research is never checkpointed as complete", () => headless(async () => {
  const run = pipeline({onStart: () => ({ stopReason:"completed",value:[] })});
  run.state.scheduled_slot = true;
  await assert.rejects(run.execute(), /没有可用的基础研究结果/);
  assert.equal(run.state.checkpoints.base_research, undefined);
}));

test("scheduled valid WATCH and evidence-only observations do not request recovery", () => headless(async () => {
  for (const count of [2,4]) {
    const run = pipeline({onStart(stage) {
      if (stage === "base_research") return {stopReason:"completed",value:[baseRow("AAPL",count)]};
      if (stage === "final_decision" && count === 4) return {stopReason:"completed",value:{decisions:[{symbol:"AAPL",action:"WATCH"}]}};
    }});
    run.state.scheduled_slot = true;
    const result = await run.execute();
    assert.equal(result.status, "ready_for_execution");
    assert.equal(result.decisions[0].action, "WATCH");
  }
}));

// Server-only upgrade. These tests use the actual stage executor with fixture responses.
test("serial US round saves every stock and repairs only the omitted analyst", () => headless(async () => {
  const prior = process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE="1";
  try {
    const symbols=["AAPL","BB","CC","DD"], calls=[];
    const run = pipeline({symbols,sharedResearch:true,onStart(stage,signal,state,args){
      assert.ok([1,2].includes(args.roleLimit));
      if(stage==="base_research"){
        const code=args.symbols[0];
        assert.equal(args.symbols.length,1);
        calls.push(code+"-"+args.roles.length);
        const value=baseRow(code);
        value.analyses=value.analyses.filter(x=>args.roles.includes(x.role));
        if(code==="BB" && args.roles.length===4) value.analyses.pop();
        return {stopReason:"completed",value:[value]};
      }
      if(stage==="research_debate"){
        const code=args.research[0].symbol;
        assert.equal(args.research.length,1);
        assert.equal(args.research[0].analyses.length,4);
        calls.push("debate-"+code);
        return {stopReason:"completed",value:[debateRow(code)]};
      }
      calls.push(stage);
      const decisions=symbols.map(symbol=>({symbol,action:"WATCH"}));
      return {stopReason:"completed",value:stage==="risk_review"?{views:[{},{},{}],manager:{decisions}}:{decisions}};
    }});
    run.state.scheduled_slot=true;
    run.state.checkpoints.screening={result:{selection_version:4,research_symbols:symbols,scored_count:59}};
    const response=await run.execute();
    assert.deepEqual(calls,["AAPL-4","debate-AAPL","BB-4","BB-1","debate-BB","CC-4","debate-CC","DD-4","debate-DD","portfolio_draft","risk_review","final_decision"]);
    assert.deepEqual(Object.keys(run.archives.stock_progress.debates),symbols);
    assert.equal(response.decisions.length,4);
  } finally {
    if(prior===undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE=prior;
  }
}));

test("pending conditions survive unanimous nominal votes",()=>{
  for(const change of [{entry_status:"pending"},{prerequisite:"filing"},{watch_trigger:120},{entry_status:"veto"}]){
    const p=reviewVotes([buy,buy,{...buy,...change},buy]);
    assert.equal(p.action,"WATCH");
    assert.equal(p.target_weight,0);
  }
});

test("net boundary, completed breakout bar and conflicting sale date",()=>{
  const decision={symbol:"TEST",action:"BUY",downside_stop:95,upside_target:115,max_buy_price:103};
  const context={price:103,time:"2026-12-23 10:10:00"};
  const check = x=>entryReview(decision,{...context,...x},decision,false,true);
  assert.equal(check({}).buy_consensus.first_blocker,"net_reward_risk");
  assert.equal(check({price:100}).max_buy_price,102.90);
  assert.equal(check({price:100}).entry_review.net_ceiling,102.80);
  const active_plan={start:"2026-12-20",watch_trigger:99,watch_direction:"above"};
  const bar={date:"2026-12-22",close:100};
  for(const volume_ratio_20 of [.63,.82,1.03]) {
    const result=check({price:100,active_plan,completed_bar:{...bar,volume_ratio_20}});
    assert.equal(result.action,volume_ratio_20>=1?"BUY":"WATCH");
  }
  for(const row of [{...exitRow,reason:"预计2026年中交割"},{...exitRow,future_event_date:"2026-12-01"}]){
    const result=reviewHoldings([{symbol:"MOD",shares:23,...quote}],{decisions:[row]},
      {manager:{decisions:[exitRow]}},[exitRow],.6)[0];
    assert.equal(result.action,"HOLD");
    assert.equal(result.holding_review.blocker,"event_date");
  }
});

test("lost worker resumes at first unfinished stock and never accepts another cycle",async()=>{
  const {researchSerial}=await import("../../dsh-investment-tools/lib/stock-serial.js");
  const log=[];
  let snapshot, fail=true;
  const config={
    symbols:["AA","BB","CC"],cycle:"first",version:"v",
    collect:async symbol=>({symbol}),
    base:async symbol=>{log.push("base-"+symbol);return baseRow(symbol);},
    validate:row=>({...row,missing_roles:[]}),
    debate:async ({symbol})=>{
      log.push("debate-"+symbol);
      if(symbol==="BB" && fail)throw new Error("worker interrupted");
      return debateRow(symbol);
    },
    save:async state=>{snapshot=structuredClone(state);},check:async()=>{}
  };
  await assert.rejects(researchSerial(config),/interrupted/);
  fail=false;
  await assert.rejects(researchSerial({...config,restore:snapshot,cycle:"other"}),/Incompatible/);
  const result=await researchSerial({...config,restore:snapshot});
  assert.deepEqual(log,["base-AA","debate-AA","base-BB","debate-BB","debate-BB","base-CC","debate-CC"]);
  assert.deepEqual(Object.keys(result.debates),config.symbols);
});
