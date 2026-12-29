import test from "node:test";
import assert from "node:assert/strict";
import {SIX_US,strategyAgent,strategyDecision} from "../../dsh-investment-tools/lib/strategy-entry.js";

function input(profile="neutral") {
  const symbol="TEST", day="2026-12-28";
  const stock={symbol,analyses:["technical","news","sentiment","fundamentals"].map(role=>({
    role,evidence:[{claim:"verified",source:"fixture",id:role}]
  }))};
  const layers=Array.from({length:4},()=>[{symbol,action:"WATCH",strategy_effect:"neutral",entry_status:"reserve",
    evidence_ids:["technical"],buy_veto:false,target_weight:0}]);
  return {stock,layers,policy:{profile,limits:{single_stock_max_pct:8,min_confidence:.60}},
    candidate:{research_selected:true,quant_score:78,research_score:73,strategy_entry:{symbol,day,
      version:SIX_US,reference:100,target:106,stop:97,vol:.02,signals:[{arm:"F",strength:.8}]}},
    context:{price:100,time:"2026-12-29 10:30:00",completed_bar:{date:day,close:100}}};
}

test("position size respects mandate, signal agreement, volatility and adverse evidence",()=>{
  const args=input(), buy=strategyDecision(args);
  assert.equal(buy.action,"BUY");
  assert.equal(buy.buy_consensus.votes,null);
  assert.ok(buy.target_weight<.08);
  assert.ok(strategyDecision(input("conservative")).target_weight<buy.target_weight);
  assert.ok(strategyDecision(input("aggressive")).target_weight>buy.target_weight);
  args.candidate.strategy_entry.signals.push({arm:"D",strength:.6});
  const multi=strategyDecision(args);
  assert.ok(multi.target_weight>buy.target_weight);
  assert.deepEqual(multi.strategy_entry.arms,["F","D"]);
  args.layers[1][0].strategy_effect="reduce";
  assert.ok(Math.abs(strategyDecision(args).target_weight*2-multi.target_weight)<.000002);
  args.candidate.strategy_entry.vol=.05;
  assert.ok(strategyDecision(args).target_weight<multi.target_weight/2);
});

test("one material objection or a failed evidence/market check blocks this ticker",()=>{
  for(const change of [
    a=>a.layers[2][0].strategy_effect="invalidate", a=>a.layers[1][0].buy_veto=true,
    a=>a.layers[0][0].entry_status="pending", a=>a.layers[3][0].action="SELL",
    a=>delete a.layers[0][0].entry_status, a=>delete a.layers[1][0].buy_veto,
    a=>a.layers[0][0].evidence_ids=["other"], a=>a.layers[1].push(a.layers[1][0]),
    a=>a.layers[0][0].prerequisite="event pending", a=>a.stock.analyses.pop(), a=>a.held=true,
    a=>a.layers[2][0].advisory_only=true, a=>a.context.completed_bar.date="2026-12-24",
    a=>a.context.price=102, a=>a.context.price=96, a=>a.context.completed_bar.close=105,
    a=>a.candidate.quant_score=54, a=>a.policy.limits.min_confidence=.95,
    a=>a.layers[0][0].future_event_date="2025-01-01", a=>a.candidate.strategy_entry.signals=[],
    a=>a.candidate.strategy_entry.signals[0].branch="breakout"
  ]){
    const args=input(); change(args);
    const result=strategyDecision(args);
    assert.equal(result.action,"WATCH",String(change));
    assert.equal(result.target_weight,0);
  }
});

const roster={candidates:["IBM","DIS","ABBV","META"],held:["CSCO","APP","PLTR"],
  ids:{IBM:["ibm-1"],DIS:[],ABBV:[],META:["meta-1"]}};
const ballot=(symbol,action="WATCH",entry_status="reserve")=>({
  symbol,action,entry_status,strategy_effect:"neutral",watch_note:"等待更好的观察点",
  evidence_ids:["technical"],reason:"reviewed",confidence:.8,target_weight:0
});

test("recover only missing names, keep original veto and never accept an unsolicited replacement",async()=>{
  for (const label of ["portfolio-draft","risk-manager","portfolio-manager"]) {
    const prompts=[];
    const result=await strategyAgent(async prompt=>{
      prompts.push(prompt);
      return prompts.length===1 ? {summary:"original",decisions:[
        ballot("IBM","WATCH","veto"),...roster.held.map(s=>ballot(s,"HOLD")),ballot("EXTRA")]} :
        {summary:"retry",decisions:roster.candidates.map(s=>ballot(s))};
    },"review",{label},roster);
    assert.equal(prompts.length,2);
    assert.match(prompts[0],/共 7 条/);
    assert.match(prompts[1],/新候选 \["DIS","ABBV","META"\]，原持仓 \[\]/);
    assert.doesNotMatch(prompts[1],/ibm-1/);
    assert.equal(result.summary,"original");
    assert.deepEqual(result.decisions.map(v=>v.symbol),[...roster.candidates,...roster.held]);
    assert.deepEqual(result.strategy_coverage.repaired,roster.candidates.slice(1));
    assert.equal(result.decisions[0].buy_veto,true);
    assert.equal(result.decisions[1].buy_veto,false);
  }
});

test("one retry maximum, no inferred votes for missing, repeated or contradictory names",async()=>{
  let calls=0;
  const result=await strategyAgent(async()=>++calls===1 ?
    {decisions:[ballot("IBM"),ballot("IBM","WATCH","veto"),ballot("APP","SELL","pending")]} :
    {decisions:[ballot("META"),ballot("META"),ballot("DIS")]},
    "review",{label:"risk-manager"},roster);
  assert.equal(calls,2);
  assert.deepEqual(result.strategy_coverage.duplicates,["IBM","META"]);
  assert.deepEqual(result.strategy_coverage.missing,["IBM","ABBV","META","CSCO","PLTR"]);
  assert.deepEqual(result.decisions.map(x=>x.symbol),["DIS","APP"]);
  assert.equal(result.decisions[1].advisory_only,true);
  const args=input();
  args.layers[2]=[];
  assert.equal(strategyDecision(args).buy_consensus.first_blocker,"incomplete_review");
});

test("soft observations do not block, true conditions and conflicting old fields still block", async()=>{
  for(const [fields,expected] of [
    [{watch_note:"prefer a dip"},"BUY"],[{entry_status:"pending"},"WATCH"],
    [{entry_status:"veto"},"WATCH"],[{strategy_effect:"invalidate"},"WATCH"],
    [{advisory_only:true},"WATCH"],[{prerequisite:"await announcement"},"WATCH"],
    [{buy_veto:true},"WATCH"],[{future_event_date:"2025-01-01"},"WATCH"]
  ]){
    const args=input();
    const adapted=await strategyAgent(async()=>({...ballot("TEST"),...fields}),"review",
      {label:"TEST:trader"},{candidates:["TEST"],held:[],ids:{TEST:["technical"]}});
    args.layers[0]=[adapted];
    assert.equal(strategyDecision(args).action,expected,JSON.stringify(fields));
  }
});

test("a pending role identifies the unresolved condition in the final decision",()=>{
  const args=input();
  Object.assign(args.layers[2][0],{entry_status:"pending",buy_veto:true,reason:"财报口径冲突待核验"});
  const row=strategyDecision(args);
  assert.equal(row.action,"WATCH");
  assert.equal(row.buy_consensus.blocked_by,"risk");
  assert.match(row.reason,/风险复核.*财报口径冲突待核验/);
});
