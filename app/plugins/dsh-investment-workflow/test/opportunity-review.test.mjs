import test from "node:test";
import assert from "node:assert/strict";
import {opportunityPacket,prefilter,opportunitySchemas,buildPlans,reviewOpportunities,scorePlan,studyAccount} from "../../dsh-investment-tools/lib/opportunity-review.js";
import {entryMath} from "../../dsh-investment-tools/lib/round-review.js";

function quote() {
  return {symbol:"TEST",snapshot:{ok:true,realtime:{price:100,prev_close:101,open:99,time:"2026-12-23 11:30:00",volume:9e8},
    indicators:{mas:{ma20:999},atr:999}},history:{data:Array.from({length:21},(_,i)=>({
      date:"2026-12-"+String(i+1).padStart(2,"0"),low:96,high:i===3?118:102,close:101,volume:i===20?200:100}))}};
}
const portfolio={cash:80000,total_equity:100000,holdings:[]};
function fixture(profile="neutral",count=3,symbol="TEST"){
  const analyses=["fundamentals","technical","news","sentiment"].map((r,i)=>({symbol,role:r+"_analyst",
    direction_grade:5,quality_grade:5,grade_basis:"cited fact",evidence:[{id:"e"+i,source:"source",claim:"fact"}]}));
  const stock={symbol,analyses};
  const sides=["bull","bear"].map((side,i)=>({symbol,side,thesis:side,evidence_ids:["e"+i]}));
  const mandate={profile,max_position_pct:12,max_order_value_pct:5,max_cycle_turnover_pct:20,
    max_total_position_pct:75,min_cash_reserve_pct:25,max_orders_per_cycle:3,max_daily_trades:6};
  const manager={symbol,plans:[{plan_id:"repair",target_ref:"high20",stop_ref:"low5",first_resistance_ref:"prev_high",
    target_basis:"target",stop_basis:"structural",invalidation:"invalid",breakout_case:"reason",readiness:"now",
    prerequisite:"",watch_ref:"",watch_direction:"none",watch_expiry_days:0,debate_grade:5,
    evidence_ids:["e0"],counter_evidence_ids:["e1"]}]};
  const facts=opportunityPacket(quote()).market_facts;
  const plans=buildPlans(manager,facts,analyses);
  const entries={[symbol]:{price:100,time:facts.time}};
  const layers=[1,2,4,3].map((n,i)=>{
    const yes=n<=count;
    const vote={plan_id:"repair",confidence:.23,reason:"fact",evidence_ids:["e0"],
      entry_status:yes?"support":"reserve",...(yes?{target_weight:.08,max_buy_price:101}:{}),
      ...(i===2?{permission:"allow_normal",weight_cap:.04,fill_cap:101}:{})};
    return [{symbol,action:yes?"BUY":"WATCH",target_weight:yes?.08:0,reason:"judgment",plan_votes:[vote]}];
  });
  return {stock,sides,manager,facts,plans,entries,layers,mandate};
}
const decide=f=>reviewOpportunities([f],portfolio)[0];
test("positive and negative evidence move scores symmetrically at each quality level",()=>{
  const {stock,plans,sides}=fixture();
  for (const role of stock.analyses) {
    for (const quality of [1,2,3,4,5]) {
      const scores=[1,2,3,4,5].map(direction=>{
        role.quality_grade=quality;
        role.direction_grade=direction;
        return scorePlan(stock,plans[0],sides);
      });
      const pts=scores.map(x=>x.opportunity_score);
      assert.equal(pts[0]+pts[4],2*pts[2]);
      assert.equal(pts[1]+pts[3],2*pts[2]);
      assert.deepEqual(scores.map(x=>x.grades[role.role]),quality<3 ? [null,null,null,null,null] :
        quality===5 ? [1,2,3,4,5] : [2,2,3,4,4]);
    }
  }
});
test("unknown direction, unavailable data, opposing facts and archived r2 scores stay distinct",()=>{
  const f=fixture("neutral",4),a=f.stock.analyses[2];
  const run=()=>scorePlan(f.stock,f.plans[0],f.sides);
  a.direction_grade=3;
  const balanced=run();
  assert.equal(balanced.grades.news_analyst,3);
  a.stance="unknown";
  a.direction_grade=1;
  assert.equal(run().grades.news_analyst,null);
  assert.equal(run().opportunity_score,balanced.opportunity_score);
  a.quality_grade=1;
  const current=decide(f);
  assert.equal(current.action,"WATCH");
  assert.ok(current.buy_consensus.blockers.includes("missing_evidence"));
  assert.equal(current.plan_reviews[0].grades.news_analyst,null);
  const old=reviewOpportunities([f],portfolio,{plan_version:"opportunity-v4",plan_revision:2})[0];
  assert.equal(old.plan_reviews[0].grades.news_analyst,1);
  assert.equal(current.opportunity_score-old.opportunity_score,5);
  assert.equal(old.action,"WATCH");
  const missingDebate=fixture();
  missingDebate.sides.pop();
  assert.equal(decide(missingDebate).plan_reviews[0].grades.debate,null);
  assert.equal(decide(missingDebate).action,"WATCH");
});
test("same-day bars, stale indicators and future filings cannot create a signal",()=>{
  const p=quote();
  p.history.data.push({date:"2026-12-23",high:99999,low:1,close:400});
  p.fundamentals={records:[{disclosed_at:"2026-12-24"}]};
  const clean=opportunityPacket(p),facts=clean.market_facts;
  assert.equal(facts.levels.ma20.price,100.95);
  assert.equal(facts.atr,6);
  assert.equal(facts.volume_ratio_20,2);
  assert.equal(facts.recent_release,false);
  assert.equal(facts.levels.high20.price,118);
  assert.equal(clean.snapshot.realtime.volume,undefined);
  assert.equal(clean.history.data.length,21);
  assert.deepEqual(prefilter(clean).lanes.filter(x=>!x.reason).map(x=>x.name),["repair"]);
  p.snapshot.realtime.prev_close=55;
  assert.equal(prefilter(opportunityPacket(p)).reason,"history_unverified");
  assert.equal(p.history.data.length,22);
});
test("four lanes require structural risk, observed volume or prior disclosure where applicable",()=>{
  const p=quote();p.fundamentals={records:[{disclosed_at:"2026-12-21"}]};
  const check=name=>prefilter(opportunityPacket(p)).lanes.find(l=>l.name===name).reason;
  assert.equal(check("event"),null);
  p.snapshot.realtime.price=101;
  assert.equal(check("pullback"),null);
  Object.assign(p.snapshot.realtime,{price:119,high_52w:170});
  assert.equal(check("breakout"),null);
  p.history.data.at(-1).volume=60;
  assert.equal(check("breakout"),"setup_absent");
  p.snapshot.realtime.price=101;
  p.history.data[3].high=107;
  assert.equal(check("pullback"),"net_reward_risk");
});
test("risk contract is separate, confidence never authorizes a missing permission",()=>{
  const original={baseResearch:{properties:{},required:[]}};
  for (const k of ["portfolio","riskManager","finalDecision"]) original[k]={properties:{decisions:{}}};
  const schema=opportunitySchemas(original);
  assert.ok(schema.riskManager.properties.decisions.items.properties.plan_votes.items.required.includes("permission"));
  assert.equal(schema.trader.properties.plan_votes.items.properties.permission,undefined);
  assert.deepEqual(original.baseResearch.properties,{});
  const f=fixture();
  for(const v of f.layers) v[0].plan_votes[0].confidence=1;
  delete f.layers[2][0].plan_votes[0].permission;
  assert.equal(decide(f).action,"WATCH");
});
test("profile applies a single discount even when risk reserves, 2/4 is aggressive only",()=>{
  for(const [profile,w] of [["conservative",.01],["neutral",.02],["aggressive",.03]]){
    const f=fixture(profile);
    assert.equal(decide(f).target_weight,w);
    assert.equal(decide(f).target_weight,w);
    assert.equal(decide(fixture(profile,4)).target_weight,.04);
    assert.equal(decide(fixture(profile,2)).target_weight,profile==="aggressive"?.005:0);
    assert.equal(decide(fixture(profile,1)).action,"WATCH");
  }
  const f=fixture("neutral",4);
  f.layers[2][0].plan_votes[0].permission="allow_probe";
  assert.equal(decide(f).target_weight,.02);
  f.layers[2][0].plan_votes[0].weight_cap=.006;
  assert.equal(decide(f).target_weight,.006);
});
test("veto, pending, stock restrictions, mixed IDs, conflicting dates, cost, grades and malformed limits fail closed",()=>{
  for(const mutate of [
    f=>f.layers[2][0].plan_votes[0].permission="pending",
    f=>f.layers[2][0].plan_votes[0].permission="deny",
    f=>f.layers[2][0].plan_votes[0].fill_cap=100,
    f=>f.layers[0][0].plan_votes[0].entry_status="veto",
    f=>f.layers[0][0].plan_votes[0].entry_status="pending",
    f=>f.layers[0][0].buy_veto=true,
    f=>f.layers[1][0].prerequisite="wait",
    f=>f.layers[0][0].plan_votes[0].plan_id="trend",
    f=>f.layers[0][0].plan_votes[0].evidence_ids=["other"],
    f=>f.layers[3].push(f.layers[3][0]),
    f=>f.layers[0][0].future_event_date="2025-01-01",
    f=>f.entries.TEST.price=117,
    f=>f.stock.analyses[0].direction_grade=42,
    f=>f.stock.analyses.forEach(a=>a.quality_grade=1),
    f=>f.sides.pop(),f=>delete f.mandate.max_orders_per_cycle,
    f=>f.mandate.profile="invalid"
  ]) {
    const f=fixture("aggressive",4);mutate(f);
    assert.equal(decide(f).action,"WATCH",String(mutate));
  }
});
test("calculated scores, no cross-stock budget reuse and no reliance on hypothetical sales",()=>{
  const a=fixture("neutral",4,"A"), b=fixture("neutral",4,"B");
  a.stock.analyses[0].direction_grade=3;
  assert.equal(scorePlan(a.stock,a.plans[0],a.sides).opportunity_score,90);
  const rows=reviewOpportunities([a,b],{...portfolio,cash:30000});
  assert.equal(rows[1].target_weight,.04);
  assert.equal(rows[0].target_weight,.01);
  assert.equal(reviewOpportunities([a],{...portfolio,daily_trades:6})[0].action,"WATCH");
  assert.equal(reviewOpportunities([b],{...portfolio,holdings:[{code:"B"}]})[0].action,"WATCH");
  assert.equal(reviewOpportunities([a],portfolio,{limits:{max_order_value_pct:1}})[0].target_weight,.01);
});
test("paper account marks, exchange-local trade dates, drawdown and position limits are binding",()=>{
  const raw={cash:80000,highWaterMark:125000,holdings:[{code:"OTHER",shares:200,lastPrice:90}],
    tradeHistory:[{date:"2026-12-24T00:30:00+08:00"},{date:"2026-12-23",status:"rejected"}]};
  const account=studyAccount(raw,"2026-12-23",{OTHER:{fresh:true,price:100}});
  assert.equal(account.total_equity,100000);
  assert.equal(account.daily_trades,1);
  assert.equal(raw.holdings[0].lastPrice,90);
  for (const limits of [{max_position_count:1},{max_drawdown_pct:-12},{max_daily_trades:1}])
    assert.equal(reviewOpportunities([fixture()],account,{limits})[0].action,"WATCH");
});
test("invalid waits never enter the queue, above-cap alerts require a new decision",()=>{
  const f=fixture();
  const raw=f.manager.plans[0];
  Object.assign(raw,{readiness:"pending",watch_direction:"below",watch_ref:"prev_high",prerequisite:"confirm",watch_expiry_days:3});
  const build=()=>buildPlans(f.manager,f.facts,f.stock.analyses);
  assert.ok(build()[0].blockers.includes("invalid_trigger"));
  raw.watch_direction="above";raw.watch_expiry_days=21;
  assert.ok(build()[0].blockers.includes("invalid_trigger"));
  raw.watch_expiry_days=5;raw.watch_ref="high20";
  f.plans=build();
  let row=decide(f);
  assert.equal(row.action,"WATCH");assert.equal(row.needs_new_plan,true);
  assert.equal(row.max_buy_price,undefined);
  raw.watch_ref="prev_high";f.plans=build();row=decide(f);
  assert.equal(row.max_buy_price,entryMath(118,96,100).fill_ceiling);
  assert.equal(row.watch_expiry_days,5);
});

test("position and exit notes stay scoped, real entry requirements and ambiguous legacy text block",()=>{
  const f=fixture("neutral",4), risk=f.layers[2][0];
  risk.plan_votes[0].permission="allow_probe";
  f.plans.push({...f.plans[0],plan_id:"trend",readiness:"pending",eligible:false,blockers:["not_ready"],
    watch_direction:"above",watch_trigger:117,watch_expiry_days:5,needs_new_plan:true,prerequisite:"confirm"});
  for(const [r] of f.layers)r.plan_votes.push({...r.plan_votes[0],plan_id:"trend",entry_status:"pending",
    permission:"pending",entry_condition:"close above resistance"});
  for(const text of ["Exit only after stop","仅另一套方案需要等待确认","仅限小仓试探，触及止损后退出","Only trend needs confirmation"]){
    risk.prerequisite=text;
    assert.equal(decide(f).target_weight,.02,text);
  }
  risk.buy_veto=false;
  for (const text of ["wait","等财报后买入","仅限试探，必须先站稳均线","repair 方案需确认","unknown",
      "不将盘中高点视为收盘确认","trend 方案需收盘确认且本股停牌时不得入场",
      "硬止损为收盘跌破96；若必须等公告后才可开仓则后续减仓"]){
    risk.prerequisite=text;
    assert.equal(decide(f).action,"WATCH",text);
  }
  delete risk.prerequisite;
  Object.assign(risk.plan_votes[0],{exit_condition:"break support",position_note:"limited size"});
  assert.equal(decide(f).target_weight,.02);
  risk.plan_votes[0].entry_condition="waiting for release";
  const out=decide(f);
  assert.equal(out.action,"WATCH");
  assert.equal(out.plan_id,"repair");
  assert.equal(out.buy_consensus.votes,4);
  assert.ok(out.buy_consensus.blockers.includes("risk_pending"));
  assert.equal(out.watch_trigger,undefined);
  assert.equal(out.plan_reviews.find(p=>p.plan_id==="trend").watch_trigger,117);
  delete risk.plan_votes[0].entry_condition;
  risk.stock_entry_condition="suspension";
  assert.equal(decide(f).action,"WATCH");
});

test("traceable mixed evidence can support a bounded probe, weak core or bearish consensus cannot",()=>{
  const f=fixture("neutral",4);
  f.stock.analyses.forEach((a,i)=>Object.assign(a,{quality_grade:3,direction_grade:[3,2,3,2][i]}));
  f.plans[0].debate_grade=2;
  const out=decide(f);
  assert.equal(out.evidence_quality,.6);
  assert.equal(out.action,"BUY");
  assert.equal(out.target_weight,.02);
  assert.equal(out.buy_consensus.sizing,"probe");
  f.stock.analyses[0].quality_grade=2;
  assert.equal(decide(f).action,"WATCH");
  f.stock.analyses.forEach(a=>Object.assign(a,{quality_grade:3,direction_grade:1}));
  assert.equal(decide(f).action,"WATCH");
  const missing=fixture("neutral",4);
  missing.stock.analyses[2].quality_grade=1;
  assert.equal(decide(missing).action,"WATCH");
});

test("market facts reject impossible 52 week ranges and expose deterministic moving average relations",()=>{
  const q=quote();
  Object.assign(q.snapshot.realtime,{high_52w:102,low_52w:97});
  const out=opportunityPacket(q);
  assert.equal(out.market_facts.levels.high52w,undefined);
  assert.equal(out.snapshot.realtime.high_52w,undefined);
  assert.equal(out.snapshot.realtime.low_52w,undefined);
  assert.equal(out.market_facts.price_vs.ma5,"below");
  assert.equal(q.snapshot.realtime.high_52w,102);
});

test("over-ceiling alerts cannot be used as pending entries or carry a fill limit",()=>{
  const f=fixture();
  Object.assign(f.manager.plans[0],{readiness:"pending",watch_direction:"above",watch_ref:"high20",
    prerequisite:"reconsider after breakout",watch_expiry_days:5});
  f.plans=buildPlans(f.manager,f.facts,f.stock.analyses);
  const r=decide(f);
  assert.equal(r.plan_reviews[0].trigger_kind,"reassess");
  assert.equal(r.plan_reviews[0].needs_new_plan,true);
  assert.equal(r.max_buy_price,undefined);
  assert.equal(r.action,"WATCH");
  assert.match(r.reason,/重建|重新/);
});

test("price comparison warnings and metadata are independent from the archived votes",()=>{
  const f=fixture("neutral",4),q=quote();
  q.news={items:[{published_at:"2026-12-24T01:00:00Z"},{published_at:"2026-12-22"},{published_at:null}]};
  q.fundamentals={records:[{disclosed_at:"2026-12-20"},{disclosed_at:"2026-12-29"}],
    degraded:true,gaps:["cash_flow_operating"]};
  q.screening={review_alert:{needs_new_plan:true,plan_id:"trend"}};
  const data=opportunityPacket(q);
  f.facts=data.market_facts;
  assert.equal(f.facts.review_alert.needs_new_plan,true);
  assert.equal(data.news.items.length,2);
  assert.equal(q.news.items.length,3);
  f.layers[1][0].reason="现价100高于ma5/ma10/ma20";
  const audit=decide(f).fact_check;
  assert.equal(audit.averages.ma5.relation,"below");
  assert.deepEqual(audit.conflicts,["draft/ma5","draft/ma10","draft/ma20"]);
  assert.deepEqual(audit.news,{total:2,dated:1,verified:0});
  assert.deepEqual(audit.financials,{reports:1,degraded:true,gaps:["cash_flow_operating"]});
});

test("an evidence identifier from another stock cannot validate a ballot",()=>{
  const f=fixture("neutral",4);
  f.stock.analyses.push({symbol:"OTHER",role:"news_analyst",evidence:[{id:"foreign",source:"news",claim:"fact"}]});
  f.layers[2][0].plan_votes[0].evidence_ids=["foreign"];
  assert.ok(decide(f).buy_consensus.blockers.includes("risk_invalid"));
});

test("a probe still requires full evidence, sufficient room, and risk permission",()=>{
  for (const change of [
     f=>f.layers[2][0].plan_votes[0].permission="deny",
     f=>f.layers[2][0].plan_votes[0].permission="pending",
     f=>f.layers[0][0].plan_votes[0].entry_status="reserve",
     f=>f.plans[0].upside_target=107,
     f=>f.plans[0].debate_grade=1,
     f=>f.sides.pop(),
     f=>f.stock.analyses[0].evidence=[],
     f=>f.mandate.profile="conservative"
  ]){
    const f=fixture("neutral",4);
    f.stock.analyses.forEach((a,i)=>Object.assign(a,{quality_grade:3,direction_grade:[3,2,3,2][i]}));
    Object.assign(f.plans[0],{debate_grade:2,upside_target:110});
    assert.equal(decide(f).action,"BUY");
    change(f);
    assert.equal(decide(f).action,"WATCH",String(change));
  }
});
