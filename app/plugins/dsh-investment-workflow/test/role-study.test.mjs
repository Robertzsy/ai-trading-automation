import {test} from "node:test";
import assert from "node:assert/strict";
import {runInNewContext} from "node:vm";
import {registerAnalysisWorkflow, WORKFLOW_AGENT_SCHEMAS, reviewDecisions} from "../../dsh-investment-tools/lib/analysis-workflow.js";
import {ROLE_TASKS, STUDY, studySchemas, studyInstructions} from "../../dsh-investment-tools/lib/role-study.js";

const symbol = "ABC";
const roles = Object.keys(ROLE_TASKS).slice(0,4);
const mandate = {profile:"neutral", max_position_pct:10,max_order_value_pct:5,three_vote_size_pct:25,min_confidence:.6};
const buy = {symbol,action:"BUY",entry_status:"support",confidence:.82342,target_weight:.04123,reason:"vote-private",
  max_buy_price:100, downside_stop:90, upside_target:118, evidence_ids:["e1"]};
const base = role => ({symbol, role, summary:"core-fact", data_quality:"verified", stance:"bullish", evidence_quality:.9,
  risks:["material-counterexample"], confidence:.71119, evidence:[{id:"e1",title:"a",source:"snapshot",claim:"price 99"}]});
const research = [{symbol, analyses:roles.map(base)}];
const alternatives = {normal:"a",probe:"b",wait:"c",pass:"d"};

test("study schema isolation and policy preferences leave baseline factual roles unchanged", () => {
  const s = studySchemas(WORKFLOW_AGENT_SCHEMAS);
  assert.ok(s.trader.required.includes("alternatives"));
  assert.ok(!s.portfolio.properties.decisions.items.required.includes("alternatives"));
  assert.ok(!WORKFLOW_AGENT_SCHEMAS.trader.properties.entry_status);
  const [a,b] = ["aggressive","conservative"].map(studyInstructions);
  for (const role of roles) assert.equal(a[role],b[role]);
  assert.notEqual(a.trader,b.trader);
});

test("reservations, hard prerequisites, invalid evidence and missing votes are distinct", () => {
  const reserve = {...buy, action:"WATCH",entry_status:"reserve",buy_veto:false,optional_review_price:97,target_weight:0};
  const decide = (i, row) => {
    const votes = Array.from({length:4}, (_,n)=> n===i ? row?[row]:[] : [buy]);
    return reviewDecisions(votes[3],research,votes[0],{decisions:votes[1]},{manager:{decisions:votes[2]}},mandate,false,true)[0];
  };
  for(const i of [0,1,3]) {
    assert.equal(decide(i,reserve).target_weight,buy.target_weight*.25);
    for (const patch of [{entry_status:"pending"}, {watch_trigger:97}, {buy_veto:true}, {prerequisite:"earnings"}, {entry_status:undefined}]) {
      assert.equal(decide(i,{...reserve,...patch}).action,"WATCH");
    }
  }
  assert.equal(decide(2,reserve).action,"WATCH");
  assert.equal(decide(0,null).buy_consensus.first_blocker,"missing_or_duplicate_vote");
  assert.equal(decide(1,{...buy,evidence_ids:["bad"]}).action,"WATCH");
  assert.equal(decide(1,{...buy,watch_expiry_days:2}).action,"WATCH");
  assert.equal(decide(1,buy).target_weight,buy.target_weight);
});

async function exercise(singleConversationBaseResearch, closeArm = null, scheduled = false) {
  const prompts = {}, tools = new Map(), state = {market:"us",cycle_id:"study-offline",status:"running",
    research_study:STUDY,round_mandate:mandate,checkpoints:{},symbols:[symbol]};
  if (closeArm) Object.assign(state, {label:"close", scheduled_slot:true, research_study:closeArm,
    close_trial:{arm:closeArm}, research_policy:{version:"test"},submit:false,
    checkpoints:{screening:{result:{selection_version:4,candidates:[]}}}});
  if (scheduled) Object.assign(state,{scheduled_slot:true, research_study:null,submit:false,
    checkpoints:{screening:{result:{selection_version:4,candidates:[]}}}});
  const ctx = {on(){},get(){},workflowEngine:{
    start({script,args}) {
      const result = runInNewContext("(async()=>{"+script+"})()",{
        args,phase(){},
        async parallel(tasks){return Promise.all(tasks.map(fn=>fn()));},
        async pipeline(items,fn){return Promise.all(items.map(item=>fn(null,item)));},
        async agent(prompt,{label}) {
          prompts[label] = prompt;
          const role = label.split(":").at(-1);
          if (role === "team") return research[0];
          if (roles.includes(role)) return base(role);
          if (/^(bull|bear)-r/.test(role)) return {symbol,side:role.split("-")[0],thesis:"case",evidence_ids:["e1"],risks:[],confidence:.8};
          if (role === "research-manager") return {symbol,verdict:"reasoning",confidence:.77123,evidence_quality:.7,
            direction:"bullish",evidence_ids:["e1"],open_risks:["critical-fact"]};
          if (role === "trader") return {...buy,alternatives};
          if (role.startsWith("risk-") && role!=="risk-manager") return {role,assessment:"stress",approved:true,adjustments:[],evidence_ids:["e1"]};
          return {summary:"ok",cash_reserve_rationale:"buffer",risks:[],decisions:[{...buy,reason:role+" rationale"}]};
        }
      }).then(value=>({stopReason:"completed",value:JSON.parse(JSON.stringify(value)),agentsStarted:1}));
      return {result,async dispose(){}};
    }
  }};
  const client = {
    async get(path){
      if (path.startsWith("/api/analysis/runs?")) return {runs:[{decisions:[{action:"WATCH",reason:"previous-private"}]}]};
      if (path.startsWith("/api/portfolio/")) return {cash:10000,holdings:[],tradeHistory:[{reason:"historical-action"}]};
      if (path.includes("/analysis/run?")) return {analysis:state};
      if (path.includes("/snapshot")) return {ok:true,realtime:{price:99,time:"2026-12-18T13:00:00-05:00"}};
      if (path==="/api/mandate") return {mandate:{...mandate,profile:"aggressive"}};
      return {};
    },
    async post(path,body){
      if (closeArm && path.endsWith("/start")) {
        assert.equal(body.cycle_id,"study-offline");
        assert.equal(body.submit,false);
      }
      if (body.event==="execution_ready") {state.status="completed";state.result=body.result;}
      return {ok:true,analysis:structuredClone(state)};
    },
    async issue(){assert.fail("Read-only study attempted submission");}
  };
  registerAnalysisWorkflow(ctx,client,(_ctx,name,_description,_schema,execute)=>tools.set(name,execute),
    {sharedResearch:true,singleConversationBaseResearch});
  const output = await tools.get("investment_analysis_workflow")({market:"us",symbols:[symbol],cycle_id:state.cycle_id,
    submit:Boolean(closeArm),label:closeArm?"close":"role-study"},{agent:{}});
  if (!scheduled) assert.equal(output.study,closeArm ?? STUDY);
  assert.equal(output.execution.status,scheduled?"not_submitted":"study_only");
  assert.equal(output.decisions[0].action,"BUY");
  assert.equal(state.result.raw_final_votes[0].reason,"portfolio-manager rationale");
  for (const [label,prompt] of Object.entries(prompts)) {
    assert.match(prompt,/利多和利空采用相同的证据门槛/,label);
    assert.doesNotMatch(prompt,/不确定就 HOLD|证据不足必须 HOLD/,label);
  }
  assert.match(prompts["risk-manager"],/可通过规模管理的风险/);
  assert.match(prompts[singleConversationBaseResearch?"ABC:team":"ABC:technical_analyst"],/不降低技术评价/);
  assert.match(prompts[singleConversationBaseResearch?"ABC:team":"ABC:fundamentals_analyst"],/基期亏损/);
  assert.match(prompts["ABC:bull-r1"],/对方缺证不能证明本方成立/);
  assert.match(prompts["ABC:bear-r1"],/对方缺证不能证明本方成立/);
  if (closeArm==="consensus-watch-v1") {
    assert.match(prompts["ABC:trader"],/等待的机会成本/);
    assert.match(prompts["portfolio-manager"],/改变选择的条件/);
    assert.doesNotMatch(prompts["ABC:trader"], /alternatives/);
    assert.match(prompts["ABC:trader"], /0\.77123/);
    return;
  }
  for (const name of ["ABC:trader","portfolio-draft","risk-manager","portfolio-manager"]) {
    assert.doesNotMatch(prompts[name],/previous-private|historical-action/);
    assert.match(prompts[name],/price 99/);
    assert.match(prompts[name],/不假定初步动作/);
    assert.doesNotMatch(prompts[name],/等待的机会成本|改变选择的条件|critical-fact|0\.77123|0\.71119|material-counterexample|portfolio-draft rationale|vote-private|draft_votes|risk-manager rationale|0\.04123|0\.82342/);
    if (name!=="ABC:trader") assert.match(prompts[name],/net_reward_risk/);
  }
  if (scheduled) {
    assert.equal(output.decisions[0].entry_review.stop_scenario.weight, buy.target_weight);
    assert.match(prompts["portfolio-manager"], /独立判断本股/);
  } else assert.match(prompts["portfolio-manager"], /同等比较/);
  assert.match(prompts[singleConversationBaseResearch?"ABC:team":"ABC:news_analyst"], /首次披露/);
}
test("scheduled US paper ballots see shared facts without past or current actions",async t=>{
  const before=process.env.ATA_AUTONOMOUS_ROUND;
  t.after(()=>{if (before==null) delete process.env.ATA_AUTONOMOUS_ROUND; else process.env.ATA_AUTONOMOUS_ROUND=before;});
  process.env.ATA_AUTONOMOUS_ROUND="1";
  await exercise(false,null,true);
});
for (const single of [false,true]) test("fixed script sends isolated prompts, shared team="+single,async t=>{
  const before = process.env.ATA_AUTONOMOUS_ROUND;
  t.after(()=>{ if (before == null) delete process.env.ATA_AUTONOMOUS_ROUND; else process.env.ATA_AUTONOMOUS_ROUND = before; });
  process.env.ATA_AUTONOMOUS_ROUND = "1";
  await exercise(single);
});

for (const arm of ["consensus-watch-v1",STUDY]) test("scheduled close keeps its assigned read-only arm "+arm,async t=>{
  for (const [key,value] of Object.entries({ATA_AUTONOMOUS_ROUND:"1",ATA_READONLY_STUDY:arm,INVESTMENT_CYCLE_ID:"study-offline"})) {
    const old=process.env[key];
    t.after(()=>{ if(old==null) delete process.env[key]; else process.env[key]=old; });
    process.env[key]=value;
  }
  await exercise(false,arm);
});
