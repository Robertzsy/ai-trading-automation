import {test} from "node:test";
import assert from "node:assert/strict";
import {accountFacts,observationFacts,priceScenarios,priceCheck} from "../../dsh-investment-tools/lib/independent-review.js";
import {decisionDiagnostics,entryMath,entryReview} from "../../dsh-investment-tools/lib/round-review.js";
import {blindInput,marketFacts,pendingEntry,pricePlans} from "../../dsh-investment-tools/lib/plan-review.js";
import {opportunitySchemas,technicalAudit,checkedPlans} from "../../dsh-investment-tools/lib/opportunity-review.js";
import {WORKFLOW_AGENT_SCHEMAS} from "../../dsh-investment-tools/lib/analysis-workflow.js";

const symbol="T";
const stock={symbol,analyses:["technical","fundamentals","news","sentiment"].map(role=>({
  role,summary:"private-opinion",stance:"bullish",confidence:.777,risks:["private-risk"],
  evidence:[{id:role,source:"price",claim:"close 62.28",action:"private-action"}]
}))};
const context={price:63.76,time:"2026-12-22 10:33",previous:{action:"private-history"},
  active_plan:{watch_trigger:62,reason:"private-plan"}};
const plan={symbol,upside_target:75,downside_stop:60.65,action:"BUY",target_weight:.01,reason:"private-vote"};

test("new ballots separate an unmet condition from an already satisfied price cap",()=>{
  const s=opportunitySchemas(WORKFLOW_AGENT_SCHEMAS,true);
  for (const schema of [s.trader,...[s.portfolio,s.riskManager,s.finalDecision].map(x=>x.properties.decisions.items)]) {
    const d=schema.properties,v=d.plan_votes.items.properties;
    assert.ok(d.unmet_stock_condition && v.unmet_entry_condition);
    assert.ok(!d.stock_entry_condition && !v.entry_condition);
  }
  assert.ok(opportunitySchemas(WORKFLOW_AGENT_SCHEMAS).trader.properties.stock_entry_condition);
  const vote={entry_status:"support",max_buy_price:64,reason:"现价63.76低于上限",exit_condition:"跌破60.65退出"};
  assert.equal(pendingEntry(plan,vote),false);
  for (const field of ["unmet_entry_condition","entry_condition"]) {
    assert.ok(pendingEntry(plan,{...vote,[field]:"等待收盘"}));
  }
  for (const field of ["unmet_stock_condition","stock_entry_condition"]) {
    assert.ok(pendingEntry({...plan,[field]:"停牌待核实"},vote));
  }
});

test("a mistaken cap comparison is reported once without converting an abstention into a buy",()=>{
  const facts={price:59.43,price_vs:{},levels:{}};
  const data={plan_id:"repair",...entryMath(62.71,57.95,facts.price)};
  const view=blindInput(stock,facts,[data],true);
  assert.deepEqual(view.plans[0].price_check,{quote_vs_net_ceiling:"59.43 < 59.73",
    fill_vs_fill_ceiling:"59.49 < 59.79",within_both_caps:true});
  assert.equal(priceCheck(59.73,{...data,estimated_fill:59.79}).within_both_caps,true);
  assert.equal(priceCheck(59.74,data).within_both_caps,false);
  assert.equal(priceCheck(59.43,{...data,estimated_fill:59.80}).within_both_caps,false);
  assert.equal(priceCheck(null,data),undefined);
  const error="现价 59.43 高于净成交上限 59.73";
  const v={plan_id:"repair",entry_status:"pending",unmet_entry_condition:error,reason:error};
  const layers=[[],[{symbol,plan_votes:[v]}]];
  const audit=()=>technicalAudit(facts,stock,layers,[data]);
  assert.deepEqual(audit().conflicts,["draft/repair/net_ceiling 59.43<59.73"]);
  assert.equal(v.entry_status,"pending");
  v.unmet_entry_condition="现价59.43高于上限59.30";
  v.reason="预计成交价59.49低于成交上限59.79";
  assert.deepEqual(audit().conflicts,[]);
});

test("a feasible first alert cannot clear a second required price beyond the quote cap",()=>{
  const facts={price:59.43,atr:1,levels:{high20:{price:62.71},low5:{price:57.95},
    prev_high:{price:59.58},ma5:{price:59.858}}};
  const check=(prerequisite,independent=true)=>checkedPlans({plans:[{plan_id:"repair",
    readiness:"pending",prerequisite,watch_ref:"prev_high",watch_direction:"above",watch_expiry_days:5,
    target_ref:"high20",stop_ref:"low5",first_resistance_ref:"prev_high",breakout_case:"recovery",
    target_basis:"high",stop_basis:"low",invalidation:"break support",evidence_ids:["technical"]}]},
    facts,stock.analyses,entryMath,pricePlans,independent)[0];
  const clause="盘中价需有效站上prev_high 59.58并收复MA5 59.858，且量比明显放大";
  const p=check(clause);
  assert.equal(p.watch_trigger,59.58);
  assert.equal(p.readiness,"reassess");
  assert.equal(p.trigger_kind,"reassess");
  assert.equal(p.eligible,false);
  assert.deepEqual(p.recheck_conflict,{ref:"ma5",price:59.858,net_ceiling:59.73});
  assert.equal(check(clause,false).needs_new_plan,false);
  for(const optional of ["或收复MA5 59.858","并收复MA5 60","，无需收复MA5 59.858","；当前价未站上MA5 59.858"])
    assert.equal(check("站上prev_high 59.58"+optional).needs_new_plan,false);
});

test("voters get identical coordinates under opposing upstream decisions without changing originals",()=>{
  const view=p=>priceScenarios([stock],{T:context},[p]);
  const a=view(plan),b=view({...plan,action:"WATCH",target_weight:0,entry_status:"pending",buy_veto:true});
  assert.deepEqual(a,b);
  assert.equal(a[0].entry.recheck_levels.watch_trigger,62);
  assert.equal(a[0].stop_scenario.weight,undefined);
  assert.ok(a[0].net_reward_risk>3);
  assert.equal(a[0].analyses[0].evidence[0].claim,"close 62.28");
  const v4=blindInput(observationFacts(stock),{},[{...plan,readiness:"pending",eligible:false,debate_grade:1}],true);
  assert.equal(v4.plans[0].downside_stop,60.65);
  const account=accountFacts({cash:123,tradeHistory:["private-fill"],holdings:[{code:"T",shares:45,previous:"private-history"}]});
  assert.equal(account.holdings[0].shares,45);
  assert.doesNotMatch(JSON.stringify([a,v4,account]),/private|eligible|readiness|debate_grade|0\.777|bullish/);
  assert.equal(stock.analyses[0].summary,"private-opinion");
  assert.equal(context.previous.action,"private-history");
});

test("stop loss uses actual fraction after sizing and fees, blocked orders get no account loss",()=>{
  const s=decisionDiagnostics(plan,context).entry_review.stop_scenario;
  assert.equal(s.price_loss_pct,4.877666);
  assert.equal(s.account_loss_pct,.048777);
  assert.equal(s.net_account_loss_pct,.050611);
  const smaller=decisionDiagnostics({...plan,target_weight:.0025},context);
  assert.equal(smaller.entry_review.stop_scenario.net_account_loss_pct,.012653);
  assert.equal(decisionDiagnostics({...smaller,action:"WATCH"},context).entry_review.stop_scenario.weight,undefined);
  for(const bad of [0,-1,1.2,NaN,Infinity,"0.3"])
    assert.equal(entryMath(75,60.65,63.76,bad).stop_scenario.account_loss_pct,undefined);
  for(const bad of [null,0,75,60,NaN]) assert.equal(entryMath(75,60.65,bad,.01).stop_scenario,undefined);
  const blocked=entryReview({...plan,max_buy_price:70,upside_target:65},context,null,false,true);
  assert.equal(blocked.action,"WATCH");
  assert.equal(blocked.buy_consensus.first_blocker,"net_reward_risk");
});

test("a quote below a prior high is not a breakout even if a partial bar says otherwise",()=>{
  const data=Array.from({length:21},(_,i)=>({date:"2026-11-"+String(i+1).padStart(2,"0"),low:60,high:62.71,close:61}));
  data.push({date:"2026-11-23",high:100,low:1,close:63});
  const facts=marketFacts({snapshot:{realtime:{price:62.28,time:"2026-11-23 09:36",high:62.30}},history:{data}});
  assert.equal(facts.levels.high20.price,62.71);
  assert.equal(facts.price_vs.high20,"below");
});
