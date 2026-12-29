import {test} from "node:test";
import assert from "node:assert/strict";
import {entryMath,entryReview} from "../../dsh-investment-tools/lib/round-review.js";
import {reviewDecisions} from "../../dsh-investment-tools/lib/analysis-workflow.js";
import {decidePlans,marketFacts,researchPacket,pricePlans,planInstructions,riskLimits} from "../../dsh-investment-tools/lib/plan-review.js";

const symbol="ABC", evidence_ids=["ok"];
const stock={symbol,analyses:[1,2,3,4].map(i=>({role:"a"+i,evidence:[{id:"ok",source:"test",claim:"A"}]}))};
const mandate={profile:"neutral",min_confidence:.6,three_vote_size_pct:25,max_order_value_pct:5,max_position_pct:12};
const buy={symbol,action:"BUY",confidence:.75,target_weight:.04,evidence_ids,reason:"ready",
  max_buy_price:101.10,upside_target:109,downside_stop:96};
const reserve={symbol,action:"WATCH",target_weight:0,confidence:.4,entry_status:"reserve",buy_veto:false,evidence_ids};
const context={price:100.95,time:"2026-12-22 12:00:00"};
const review=(t,d,r,f)=>reviewDecisions([f],[stock],[t],{decisions:[d]},{manager:{decisions:[r]}},mandate)[0];

test("mixed plans never splice target and stop, uncalibrated reserve placeholders are not forecasts",()=>{
  const other={...buy,upside_target:112,downside_stop:97};
  assert.equal(review(buy,other,other,buy).buy_consensus.first_blocker,"plan_mismatch");
  assert.equal(review(buy,{...reserve,expected_return_20d:0},buy,buy).target_weight,.01);
  assert.equal(review(buy,{...reserve,expected_return_20d:0,return_basis:"model"},buy,buy).action,"WATCH");
  assert.equal(review(buy,buy,buy,{...buy,expected_return_20d:0}).action,"WATCH");
  assert.equal(review(buy,buy,buy,{...buy,plan_id:"other"}).action,"WATCH");
});

test("quote and broker limit are in different units, no double charge",()=>{
  const a=entryReview(review(buy,buy,buy,buy),context,buy,false,true);
  assert.equal(a.action,"BUY");
  assert.equal(a.entry_review.net_ceiling,100.99);
  assert.equal(a.entry_review.estimated_fill,101.05);
  assert.equal(a.max_buy_price,101.09);
  assert.equal(entryReview({...buy,max_buy_price:101.04},context,buy,false,true).action,"WATCH");
  assert.equal(entryReview(buy,{...context,price:101},buy,false,true).action,"WATCH");
});

test("use complete sessions only and remove the partial-day comparison from both packets",()=>{
  const bar=(n)=>({date:"2026-12-"+String(n).padStart(2,"0"),low:97,high:101,close:99,volume:n===21?50:100});
  const data=Array.from({length:22},(_,i)=>bar(i+1));
  data[20].low=96;data[21].low=30;
  const indicators={volume:{ratio:.25},atr:2};
  const packet={symbol,history:{data,indicators},snapshot:{realtime:{...context,volume:25},indicators,history:data}};
  const facts=marketFacts(packet), out=researchPacket(packet);
  assert.equal(facts.volume_ratio_20,.5);
  assert.equal(facts.levels.prev_low.price,96);
  assert.equal(facts.levels.low5.date,data[20].date);
  assert.equal(out.history.data.length,21);
  assert.equal(out.snapshot.realtime.volume,undefined);
  assert.ok(!JSON.stringify(out).includes('"ratio":0.25'));
  assert.equal(packet.snapshot.realtime.volume,25);
  assert.ok(planInstructions(true).bull.includes("示例"));
  assert.ok(!planInstructions(false).bull.includes("示例"));
});

const facts={...context,levels:{ma20:{price:96},high20:{price:109},prev_low:{price:97}}};
const proposal={plan_id:"repair",target_ref:"high20",stop_ref:"ma20",target_basis:"high",
  stop_basis:"swing",first_resistance_ref:"high20",invalidation:"support",readiness:"now",evidence_ids};
const prices=(...plans)=>pricePlans({plans},facts,stock.analyses,entryMath);
const plans=prices(proposal,{...proposal,plan_id:"trend",stop_ref:"prev_low"});
function ballot(repair,trend,preferred_plan="repair"){
  return [{...buy,preferred_plan,plan_votes:[repair,trend].map((entry_status,i)=>({
    plan_id:i?"trend":"repair",entry_status,target_weight:.04,confidence:.7,reason:"test",evidence_ids,max_buy_price:101.10,
  }))}];
}
const decide=(layers,cards=plans)=>decidePlans({stock,plans:cards,entries:{ABC:context},layers,mandate,english:true,review:reviewDecisions});
const yes=ballot("support","support"), one=ballot("support","reserve"), two=ballot("reserve","support","trend");
test("the final prompt exposes only enforceable limits, even when free text repeats the votes",()=>{
  const [row]=ballot("support","pending");
  const risk={views:[{role:"aggressive",assessment:"all rejected",adjustments:["3 votes"]}],
    manager:{decisions:[{...row,reason:"unanimous",target_weight:.02}]}};
  assert.deepEqual(riskLimits(risk),{constraints:[{symbol,limits:[
    {plan_id:"repair",allowed:true,max_buy_price:101.10,weight_cap:.02},
    {plan_id:"trend",allowed:false}
  ]}]});
  risk.manager.decisions[0].buy_veto=true;
  assert.ok(riskLimits(risk).constraints[0].limits.every(limit=>!limit.allowed));
});

test("count approvals per hypothesis, never issue two buys, manager veto is binding",()=>{
  assert.equal(decide([one,one,two,two]).action,"WATCH");
  const trial=decide([one,one,one,two]);
  assert.equal(trial.target_weight,.01);
  assert.equal(trial.plan_id,"repair");
  assert.equal(decide([one,one,two,one]).action,"WATCH");
  assert.equal(decide([one,one,one,ballot("pending","reserve")]).action,"WATCH");
  assert.equal(decide([yes,yes,yes,ballot("support","support","trend")]).plan_id,"trend");
  assert.equal(decide([yes,yes,yes,yes]).target_weight,.04);
  assert.equal(decide([yes,yes,yes,[{...yes[0],buy_veto:true}]]).action,"WATCH");
  assert.equal(decide([yes,yes,yes,[]]).action,"WATCH");
  assert.equal(decide([yes,yes,yes,yes],[]).action,"WATCH");
  const none=decide([one,one,two,[{...two[0],action:"WATCH",preferred_plan:"none"}]]);
  assert.equal(none.plan_id,undefined);
  assert.equal(none.plan_reviews.length,2);
});

test("unverified references, repeated ids and pending triggers never become eligible",()=>{
  assert.equal(prices(proposal,proposal).length,0);
  for(const bad of [{target_ref:"made_up"},{stop_ref:"absent"},{first_resistance_ref:"none"},
    {evidence_ids:["invented"]},{watch_ref:"stale",watch_direction:"above"},{prerequisite:"confirmation"},{readiness:"pending"}])
    assert.equal(prices({...proposal,...bad})[0].eligible,false);
  const [waiting]=prices({...proposal,readiness:"pending",watch_ref:"high20",watch_direction:"above",watch_expiry_days:4});
  assert.ok(waiting.needs_new_plan);
  assert.ok(waiting.trigger_net_reward_risk<0);
});

test("shared restrictions cannot leak from trend to repair or silently veto an exit note",()=>{
  for(const note of ["Exit only after stop","Only trend needs confirmation","触及止损后退出"]){
    const risk=ballot("support","pending");
    risk[0].prerequisite=note;
    assert.equal(riskLimits({manager:{decisions:risk}}).constraints[0].limits[0].allowed,true);
    assert.equal(decide([one,one,risk,one]).action,"BUY");
    risk[0].plan_votes[0].entry_condition="must close above MA5";
    assert.equal(decide([one,one,risk,one]).action,"WATCH");
    assert.equal(riskLimits({manager:{decisions:risk}}).constraints[0].limits[0].allowed,false);
  }
  const risk=ballot("support","pending");
  risk[0].stock_entry_condition="pending filing";
  assert.equal(decide([one,one,risk,one]).action,"WATCH");
});
