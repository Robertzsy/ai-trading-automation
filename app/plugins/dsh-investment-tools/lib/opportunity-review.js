// Opt-in paper study only. No submission, price prediction or order side effects.
import {marketFacts, researchPacket, planSchemas, planInstructions, pricePlans, pendingEntry, relation} from "./plan-review.js";
import {entryMath,entryReview} from "./round-review.js";

export const OPPORTUNITY_VERSION="opportunity-v4";
const positive=x=>Number.isFinite(x)&&x>0;
const round=x=>Math.round(x*10000)/10000;
const validDay=d=>typeof d==="string" && /^\d{4}-\d\d-\d\d$/.test(d) &&
  Number.isFinite(Date.parse(d)) && new Date(d).toISOString().slice(0,10)===d;

// The quote replaces today's unfinished close. ATR and volume are full sessions only.
export function opportunityPacket(input) {
  const source=Array.isArray(input?.history?.data)?input:{...input,history:{ok:false,data:[]}};
  const packet=researchPacket(source);
  const q=packet.snapshot?.realtime, day=String(q?.time??"").slice(0,10);
  for (const field of [packet.history,packet.snapshot]) if (field) delete field.indicators;
  delete packet.calculations;
  const excluded=packet.market_facts.excluded_fields;
  const facts=packet.market_facts=marketFacts(packet);
  if (excluded) facts.excluded_fields=excluded;
  if(packet.screening?.review_alert) facts.review_alert=packet.screening.review_alert;
  const bars=(packet.history?.data ?? []).slice(-21);
  if (!validDay(day) || !positive(q?.price) || !facts.levels.high20 || bars.length<21 ||
      (packet.history.symbol && packet.history.symbol!==packet.symbol) ||
      (packet.snapshot.symbol && packet.snapshot.symbol!==packet.symbol) ||
      packet.history?.ok===false || bars.some(b=>!validDay(b.date)||b.close<b.low||b.close>b.high) ||
      (Date.parse(day)-Date.parse(bars.at(-1).date))>5*86400000 ||
      (positive(q.prev_close) && Math.abs(bars.at(-1).close/q.prev_close-1)>.015)) {
    facts.error="history_unverified";
    return packet;
  }
  const closes=bars.map(b=>b.close);
  for (const n of [5,10,20]) {
    const avg=(q.price+closes.slice(1-n).reduce((a,b)=>a+b,0))/n;
    facts.levels["ma"+n]={price:round(avg),date:day};
  }
  facts.atr=round(bars.slice(-14).reduce((sum,b,i)=>sum+Math.max(b.high-b.low,
    Math.abs(b.high-closes[i+6]),Math.abs(b.low-closes[i+6])),0)/14);
  if (!positive(facts.atr)) facts.error="no_volatility";
  if (positive(q.high_52w)) facts.levels.high52w={price:q.high_52w,date:day};
  for (const [id,{price}] of Object.entries(facts.levels)) facts.price_vs[id]=relation(q.price,price);
  // Reference only. The manager must independently justify both exit levels.
  facts.screened_setups=prefilter(packet).lanes.filter(l=>!l.reason).map(
    ({name,targetRef,stopRef,net_ceiling,net_reward_risk})=>({name,targetRef,stopRef,net_ceiling,net_reward_risk}));
  facts.through=bars.at(-1).date;
  facts.change_5d_pct=round(100*(q.price/closes.at(-5)-1));
  facts.change_20d_pct=round(100*(q.price/closes.at(-20)-1));
  if (Array.isArray(packet.news?.items)) {
    for(const item of packet.news.items){
      // Archived providers sometimes include an ISO time in the publication field.
      const stamp=item.published_at;
      if(typeof stamp==="string" && /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/.test(stamp) &&
          validDay(stamp.slice(0,10)) && Number.isFinite(Date.parse(stamp))) item.published_at=stamp.slice(0,10);
    }
    const items=packet.news.items.filter(n=>!validDay(n.published_at) || n.published_at<=day);
    packet.news.items=items;
    delete packet.news.sources;
    facts.news_coverage={total:items.length,dated:items.filter(n=>validDay(n.published_at)).length,
      verified:items.filter(n=>n.full_text_verified===true).length};
  }
  // No undated snippets or future disclosures count as a known event.
  const reports=packet.fundamentals?.records ?? [];
  if (Array.isArray(reports)) {
    const known=reports.filter(r=>validDay(r.disclosed_at)&&r.disclosed_at<day);
    if (packet.fundamentals) {
      packet.fundamentals.records=known;
      const {degraded,gaps}=packet.fundamentals;
      facts.financial_coverage={reports:known.length,degraded:degraded===true,
        gaps:Array.isArray(gaps)?gaps.filter(g=>typeof g==="string").slice(0,8):[]};
    }
    facts.recent_release=known.some(r=>Date.parse(day)-Date.parse(r.disclosed_at)<=7*86400000);
  }
  return packet;
}

// Fixed hypotheses, not targets endorsed by an analyst. The paid stage must
// justify its own stop, target and first obstacle from the same frozen levels.
export function prefilter(packet) {
  const f=packet.market_facts,q=packet.snapshot?.realtime;
  const result={symbol:packet.symbol,price:f.price,time:f.time,lanes:[],passed:false};
  if (f.error) return {...result,reason:f.error};
  const {price:p,atr,levels:l,volume_ratio_20:volume}=f;
  const add=(name,setup,stopRef,targetRef)=>{
    const stop=l[stopRef]?.price,target=l[targetRef]?.price;
    const m=entryMath(target,stop,p);
    const reason=!setup?"setup_absent":!(stop<p && p<target)?"invalid_levels":
      p-stop<.35*atr?"tight_stop":!(m.net_reward_risk>=1.5 && m.estimated_fill<=m.fill_ceiling && p<=m.net_ceiling)?
      "net_reward_risk":null;
    result.lanes.push({name,stopRef,targetRef,stop,target,...m,reason});
  };
  const up=l.ma5.price>=l.ma20.price, recovered=positive(q.open)&&p>=q.open;
  add("breakout",p>l.high20.price && up && volume>=1.2,"low5","high52w");
  add("pullback",up && p>=l.ma20.price && p<=l.ma5.price+atr*.5,"low5","high20");
  add("repair",p<l.ma20.price && recovered && p>l.prev_low.price,"low5","high20");
  add("event",f.recent_release && recovered && volume>=1,"low5",p<l.high20.price?"high20":"high52w");
  result.passed=result.lanes.some(x=>!x.reason);
  result.reason=result.passed?null:"no_qualified_setup";
  return result;
}

export function opportunitySchemas(original, independent=false) {
  const s=planSchemas(original);
  if (independent) {
    // Explicitly name the *unsatisfied* conditions. Use the existing numerical
    // fields for caps. This ballot is shared until the risk extension below.
    const fields=s.trader.properties, vote=fields.plan_votes.items.properties;
    fields.unmet_stock_condition=fields.stock_entry_condition;
    vote.unmet_entry_condition=vote.entry_condition;
    delete fields.stock_entry_condition;
    delete vote.entry_condition;
  }
  const grade={type:"integer",enum:[1,2,3,4,5]};
  const requireFields=(schema,fields)=>{
    Object.assign(schema.properties,fields);
    schema.required.push(...Object.keys(fields));
  };
  requireFields(s.baseResearch,{direction_grade:grade,quality_grade:grade,
    grade_basis:{type:"string"}});
  requireFields(s.researchManager.properties.plans.items,{debate_grade:grade,counter_evidence_ids:{type:"array",items:{type:"string"}}});
  // In v3 all four layers share the same ballot object.
  const decisions=s.riskManager.properties.decisions;
  decisions.items=structuredClone(decisions.items);
  requireFields(decisions.items.properties.plan_votes.items,{
    permission:{type:"string",enum:["allow_normal","allow_probe","pending","deny"]},
    weight_cap:{type:"number"},fill_cap:{type:"number"}
  });
  return s;
}

export function opportunityInstructions(examples, legacyStudy=false) {
  const base=planInstructions(examples);
  const rubric="本轮仅模拟研究。direction_grade 从1到5依次为强负、偏负、中性、偏正、强正。quality_grade 从1到5依次为缺失、间接、可追溯、直接、一手交叉核实。只评本角色所依赖的证据，技术分析不因新闻无日期或财务缺项降分。grade_basis 给可复查依据，未知不等同利空。信心仅作诊断。";
  for (const [role,text] of Object.entries({
    technical_analyst:"按给定价位、完整日量比和ATR判断支撑、阻力与失效。区分突破、回踩与修复。",
    fundamentals_analyst:"只比较口径一致的已披露变化，交代利润与现金流是否兑现。",
    news_analyst:"核实催化的标的、时间、来源和新增信息，未核实摘要不能算兑现。",
    sentiment_analyst:"检验情绪与价格背离，区分独立来源和同一报道转发。"
  })) base[role]+=rubric+text+(legacyStudy ? "" :
    "在 grade_basis 对照相同期限和基准写明数据、方向依据和可推翻判断的变化。1和5都须有独立交叉验证，2和4都须有可追溯依据。正反抵消或影响有限才是中性。无可用依据时 stance=unknown、quality_grade=1、direction_grade=3仅作占位。不得将不宜入场倒推为看空。");
  return {...base,
    "research-manager":"每案给出多空证据强弱的相对裁决 debate_grade（1空方显著占优至5多方显著占优），counter_evidence_ids 引用空方最强证据。screened_setups 只是初筛假设。review_alert 仅提醒复核，needs_new_plan 为真时旧区间已不可用，按新快照独立论证目标、失效位及触发价，不能仅因到价而放行。承认缺口，不捏造反证。",
    trader:"重点检验时机、第一道阻力、等待成本和当前可交易性。",
    "portfolio-draft":"只判断边际组合贡献、资金占用和相关性，给正常仓位上限。",
    "risk-manager":"每案独立填 permission。allow_normal 或 allow_probe 允许正常或仅试探，必须另给正的 weight_cap（权重小数）和 fill_cap（含滑点，不超过方案上限）。个人 reserve 不等于否决。待核实填 pending，硬性否决填 deny，两者上限填0。",
    "portfolio-manager":"独立判断即时、等待与放弃的机会成本。程序另行执行风险许可和组合约束，不猜其他人票面。"};
}

// Self-contained so exactly the same checks run in the workflow sandbox and replay.
export function checkedPlans(manager,facts,analyses,calculate,price,independent=false) {
  return price(manager,facts,analyses,calculate).map(plan=>{
    const raw=manager.plans.find(x=>x.plan_id===plan.plan_id);
    const blockers=[...plan.blockers];
    if (facts.error || !(facts.atr>0 && facts.price-plan.downside_stop>=.35*facts.atr)) blockers.push("unverified_stop");
    if (facts.price>plan.net_ceiling) blockers.push("above_ceiling");
    if (plan.readiness==="reject") blockers.push("rejected");
    if (plan.readiness==="pending" && (!plan.watch_trigger || !plan.prerequisite?.trim())) {
      blockers.push("invalid_trigger");
      delete plan.watch_trigger;
    }
    if (plan.watch_trigger && (plan.watch_trigger>plan.net_ceiling || plan.watch_trigger>=plan.upside_target ||
        plan.watch_trigger-plan.downside_stop<.35*facts.atr)) {
      plan.needs_new_plan=true;
      plan.trigger_kind="reassess";
    }
    // A first alert can be reachable while a second required level is
    // already beyond the ceiling. Only downgrade to a fresh review. Never
    // use prose to authorize entry or to change a level or a vote.
    if (independent && plan.watch_trigger && plan.net_ceiling>0 && !plan.needs_new_plan) {
      const clause=(plan.prerequisite??"").split(/[；;。]/)[0];
      const required=/(?:^|[，,：:并且])\s*(?:盘中价|股价|现价|价格)?(?:需|须|必须|要求)?(?:有效)?(?:站上|收复|突破|站稳|高于)\s*([a-z][a-z0-9_]*)\s+(\d+(?:\.\d+)?)(?![\d.])/gi;
      if (!/或|无需|不必|不要求|不需|不以|可选|优选|最好/.test(clause)) {
        for (const [,name,n] of clause.matchAll(required)) {
          const ref=name.toLowerCase(), value=facts.levels[ref]?.price;
          if (value===Number(n) && value>plan.net_ceiling) {
            plan.recheck_conflict={ref,price:value,net_ceiling:plan.net_ceiling};
            plan.needs_new_plan=true;
            plan.trigger_kind="reassess";
            break;
          }
        }
      }
    }
    if (plan.needs_new_plan) plan.readiness="reassess";
    if (plan.readiness==="now" && (raw.watch_ref || raw.watch_direction!=="none" || raw.watch_expiry_days!==0))
      blockers.push("conflicting_trigger");
    return {...plan,blockers,eligible:!blockers.length};
  });
}

export const buildPlans=(manager,facts,analyses)=>checkedPlans(manager,facts,analyses,entryMath,pricePlans);

const bands={fundamentals_analyst:20,technical_analyst:20,news_analyst:10,sentiment_analyst:10};
// Full-size thresholds stay in place. The lower band is for well-supported,
// separately authorized paper probes only, never an override of a veto.
const profiles={conservative:{probe:.2,min:75,probeMin:55},
  neutral:{probe:.4,min:70,probeMin:45},aggressive:{probe:.6,min:65,probeMin:40}};
const grade=n=>Number.isInteger(n)&&n>=1&&n<=5;
const cited=(ids,set)=>Array.isArray(ids)&&ids.length>0&&ids.every(k=>set.has(k));
const unit=x=>positive(x)&&x<=1;
function evidenceFor(stock) {
  return new Set(stock.analyses.filter(a=>a.symbol===stock.symbol && Object.hasOwn(bands,a.role))
    .flatMap(a=>a.evidence??[]).filter(e=>e.id && e.claim?.trim() && e.source?.trim()).map(e=>e.id));
}

export function scorePlan(stock,plan,sides,legacyStudy=false) {
  const ids=evidenceFor(stock), grades={}, missing=[], indirect=[];
  let quality=0;
  for (const role of Object.keys(bands)) {
    const matches=stock.analyses.filter(a=>a.role===role && a.symbol===stock.symbol);
    const a=matches[0];
    if (matches.length!==1 || !grade(a.direction_grade) || !grade(a.quality_grade) || a.quality_grade===1 || !a.grade_basis?.trim() ||
        !a.evidence?.some(e=>ids.has(e.id) && e.claim?.trim() && e.source?.trim())) {
      missing.push(role);
      // Missing evidence still blocks entry. It has no directional sign.
      grades[role]=legacyStudy ? 1 : null;
      continue;
    }
    // Grade 3 means traceable (3/5). Indirect evidence cannot create a
    // directional edge; do not discount every grade a second time.
    if(a.quality_grade===2) indirect.push(role);
    if (legacyStudy) grades[role]=a.quality_grade===2 ? 3 : a.direction_grade;
    else if (a.quality_grade===2 || a.stance==="unknown") grades[role]=null;
    else grades[role]=a.quality_grade===5 ? a.direction_grade : Math.max(2,Math.min(4,a.direction_grade));
    quality+=a.quality_grade/20;
  }
  const replies=side=>new Set((sides??[]).filter(x=>x.symbol===stock.symbol && x.side===side && x.thesis?.trim() &&
    cited(x.evidence_ids,ids)).flatMap(x=>x.evidence_ids));
  if (!grade(plan.debate_grade)||!cited(plan.counter_evidence_ids,replies("bear"))||
      !replies("bull").size || !cited(plan.evidence_ids,ids)) missing.push("debate");
  const rr=plan.net_reward_risk;
  grades.reward_risk=rr>=3?5:rr>=2?4:rr>=1.5?3:rr>=1?2:1;
  grades.reliability=1+quality*4;
  grades.debate=missing.includes("debate") ? (legacyStudy ? 1 : null) : plan.debate_grade;
  const weights={...bands,reward_risk:20,reliability:10,debate:10};
  return {opportunity_score:round(Object.entries(weights).reduce((sum,[k,w])=>sum+w*((grades[k]??3)-1)/4,0)),
    evidence_quality:round(quality),grades,missing,indirect};
}

// Check explicit, present-tense comparisons only. Keep the original text in
// the archive. A conflict is a diagnostic, never a substitute for a ballot.
export function technicalAudit(facts,stock,layers,plans=[]) {
  if (!facts?.price_vs) return;
  const averages={},conflicts=[];
  for (const id of ["ma5","ma10","ma20"]) {
    const level=facts.levels[id]?.price;
    if (positive(level)) averages[id]={price:level,relation:relation(facts.price,level)};
  }
  const check=(role,text)=>{
    const re=/(?:现价|当前价|当前价格|盘中价)\s*(\d+(?:\.\d+)?)?\s*(?:仍|已)?(高于|低于|站上)\s*(ma(?:20|10|5)(?:\s*[/、]\s*(?:ma)?(?:20|10|5))*)(?!\d)/gi;
    for(const [,value,verb,ids] of String(text??"").matchAll(re)){
      if(value && Math.abs(Number(value)-facts.price)>.01) continue;
      for(const n of ids.match(/\d+/g)){
        const actual=averages["ma"+n]?.relation;
        if(actual && actual!==(verb==="低于"?"below":"above")) conflicts.push(role+"/ma"+n);
      }
    }
  };
  for(const a of stock.analyses) check(a.role,a.summary);
  for(const [i,group] of layers.entries()){
    const row=group?.find(x=>x.symbol===stock.symbol),role=["trader","draft","risk","final"][i];
    check(role,row?.reason);
    check(role,row?.unmet_stock_condition);
    for(const v of row?.plan_votes??[]) {
      const key=role+"/"+v.plan_id;
      const plan=plans.find(p=>p.plan_id===v.plan_id);
      for(const text of [v.reason,v.unmet_entry_condition,v.entry_condition]) {
        check(key,text);
        if (!plan || !text) continue;
        // Require both literal operands to match this plan. A personal limit
        // or a future trigger is not the current quote versus a program cap.
        const cap=/(现价|当前价|当前价格|盘中价|预计成交价)\s*(\d+(?:\.\d+)?)\s*(?:仍|已)?(高于|超过|低于|等于)\s*(?:净报价上限|净成交上限|报价上限|成交上限|上限|net_ceiling|fill_ceiling)\s*(\d+(?:\.\d+)?)(?![\d.])/gi;
        for(const [,subject,left,verb,right] of String(text).matchAll(cap)) {
          const fill=subject==="预计成交价";
          const current=fill?plan.estimated_fill:facts.price;
          const ceiling=fill?plan.fill_ceiling:plan.net_ceiling;
          if (Number(left)!==current || Number(right)!==ceiling) continue;
          const claimed=verb==="低于"?"below":verb==="等于"?"equal":"above";
          if (relation(current,ceiling)!==claimed)
            conflicts.push(key+"/"+(fill?"fill_ceiling":"net_ceiling")+" "+current+(current>ceiling?">":current<ceiling?"<":"=")+ceiling);
        }
      }
    }
  }
  return {price:facts.price,averages,conflicts:[...new Set(conflicts)],excluded:facts.excluded_fields??[],
    news:facts.news_coverage,financials:facts.financial_coverage};
}

function examine({stock,plans,sides,layers,entries,mandate,english=false,legacyStudy=false},plan) {
  const symbol=stock.symbol,ctx=entries[symbol],ids=evidenceFor(stock);
  const profile=Object.hasOwn(profiles,mandate.profile)?profiles[mandate.profile]:null;
  const blockers=[...(plan.blockers??[])];
  const math=entryMath(plan.upside_target,plan.downside_stop,ctx?.price);
  const scores=scorePlan(stock,{...plan,...math},sides,legacyStudy);
  if (!plan.eligible || !positive(ctx?.price) || !ctx.time || !(plan.downside_stop<ctx.price && ctx.price<plan.upside_target &&
      math.net_reward_risk>=1.5 && ctx.price<=math.net_ceiling && math.estimated_fill<=math.fill_ceiling)) blockers.push("not_executable");
  if (!profile) blockers.push("invalid_profile");
  if (scores.missing.length) blockers.push("missing_evidence");
  if (scores.indirect.some(r=>["technical_analyst","fundamentals_analyst"].includes(r)) ||
      scores.evidence_quality<.6) blockers.push("evidence_quality");
  const support=[],ballots=[],prices=[],weights=[];
  let risk;
  for (const [i,role] of ["trader","draft","risk","final"].entries()) {
    const rows=layers[i]?.filter(x=>x.symbol===symbol)??[];
    const row=rows[0],all=row?.plan_votes??[],v=all.find(x=>x.plan_id===plan.plan_id);
    if (rows.length!==1 || !v || all.length!==plans.length ||
        !plans.every(p=>all.filter(x=>x.plan_id===p.plan_id).length===1) ||
        !cited(v.evidence_ids,ids) || !v.reason?.trim() || !Number.isFinite(v.confidence) ||
        v.confidence<0 || v.confidence>1) {
      blockers.push(role+"_invalid");
      continue;
    }
    if (pendingEntry(row,v)) blockers.push(role+"_pending");
    if (row.buy_veto || row.advisory_only || row.forced_deployment ||
        !["BUY","WATCH"].includes(row.action)) blockers.push(role+"_blocked");
    ballots.push({role,status:v.entry_status,confidence:v.confidence,entry_condition:v.unmet_entry_condition || v.entry_condition,
      exit_condition:v.exit_condition,position_note:v.position_note,stock_entry_condition:row.unmet_stock_condition || row.stock_entry_condition});
    if (v.entry_status==="support") {
      if (row.action!=="BUY" || !unit(v.target_weight)|| !unit(row.target_weight) ||
          !(positive(v.max_buy_price)&&v.max_buy_price>=math.estimated_fill&&v.max_buy_price<=math.fill_ceiling)) {
        blockers.push(role+"_limits");
      } else {
        support.push(v);
        weights.push(Math.min(row.target_weight,v.target_weight));
        prices.push(v.max_buy_price);
      }
    } else if (v.entry_status!=="reserve") blockers.push(role+(v.entry_status==="veto"?"_veto":"_not_ready"));
    if (role==="risk") {
      risk=v;
      if (!["allow_normal","allow_probe"].includes(v.permission) || !unit(v.weight_cap) ||
          !(positive(v.fill_cap)&&v.fill_cap>=math.estimated_fill&&v.fill_cap<=math.fill_ceiling)) blockers.push("risk_permission");
    }
  }
  const votes=support.length;
  let scale=votes===4?1:votes===3?profile?.probe:votes===2&&mandate.profile==="aggressive"?.1:0;
  if (!scale) blockers.push("insufficient_votes");
  const belowNormal=profile && scores.opportunity_score<profile.min;
  if (belowNormal && !(votes===4 && scores.opportunity_score>=profile.probeMin &&
       math.net_reward_risk>=2 && scores.grades.debate>=2 && !scores.indirect.length &&
       Math.max(scores.grades.technical_analyst,scores.grades.fundamentals_analyst)>=3))
    blockers.push("opportunity_score");
  if (belowNormal || risk?.permission==="allow_probe" || scores.indirect.length)
    scale=Math.min(scale??0,profile?.probe??0);
  const consensus={profile:mandate.profile,votes,ballots,actions:Object.fromEntries(ballots.map(v=>[v.role,v.status])),
    permission:risk?.permission??"missing",normal_min:profile?.min,probe_min:profile?.probeMin,
    sizing:blockers.length?"blocked":scale===1?"normal":"probe",
    blockers,first_blocker:blockers[0]??null,scale:scale??0};
  const audit={...plan,...math,...scores,consensus};
  if (blockers.length) return {audit};
  const row={symbol,action:"BUY",plan_id:plan.plan_id,upside_target:plan.upside_target,downside_stop:plan.downside_stop,
    invalidation:plan.invalidation,reason:support.at(-1).reason,evidence_ids:[...new Set(support.flatMap(v=>v.evidence_ids))],
    confidence:Math.min(...support.map(v=>v.confidence)),max_buy_price:Math.min(...prices,risk.fill_cap),
    target_weight:Math.min(...weights),risk_cap:risk.weight_cap,buy_consensus:consensus,...scores};
  const checked=entryReview(row,ctx,undefined,english,true,layers);
  if (checked.action!=="BUY") audit.consensus={...checked.buy_consensus,sizing:"blocked"};
  return {audit,row:checked.action==="BUY"?checked:null};
}

function decide(input) {
  const {stock,plans,entries,layers,english=false}=input, symbol=stock.symbol;
  const options=plans.map(p=>examine(input,p)).sort((a,b)=>b.audit.opportunity_score-a.audit.opportunity_score);
  const plan_reviews=options.map(o=>o.audit);
  const selected=options.find(o=>o.row);
  if (selected) return {...selected.row,plan_reviews,study_only:true};
  // The decision, vote count and explanation must all refer to the same plan.
  // Other alerts remain in plan_reviews for the independent recheck queue.
  const chosen=plan_reviews.slice().sort((a,b)=>b.consensus.votes-a.consensus.votes ||
    b.opportunity_score-a.opportunity_score)[0];
  const watch=chosen && positive(chosen.watch_trigger)&&["pending","reassess"].includes(chosen.readiness) &&
    chosen.blockers.every(k=>["not_ready","net_reward_risk","above_ceiling"].includes(k));
  const names={not_ready:"等待确认",net_reward_risk:"净盈亏比不足",above_ceiling:"超出报价上限",
    not_executable:"现价方案不可执行",unverified_stop:"止损距离不合格",evidence_quality:"证据可靠性不足",
    missing_evidence:"证据缺项",opportunity_score:"机会分未达对应档位要求",risk_permission:"风控未许可",
    insufficient_votes:"支持票不足",risk_pending:"风控有未满足的入场条件"};
  const reason=chosen ? chosen.plan_id+" · "+chosen.consensus.votes+"/4 · "+
    (watch && chosen.needs_new_plan?(english?"Reassess only. ":"确认价超出可行区间，到价仅重新研究。"):"")+
    (watch && chosen.recheck_conflict ? chosen.recheck_conflict.ref+" "+chosen.recheck_conflict.price+" > "+chosen.net_ceiling+" · " : "")+
    chosen.consensus.blockers.map(k=>english?k:names[k]??k).join(" / ") :
    (english?"No verifiable plan.":"没有可复核的方案");
  const row={symbol,action:"WATCH",target_weight:0,study_only:true,buy_veto:true,plan_reviews,
    reason,confidence:0,evidence_ids:[],
    opportunity_score:chosen?.opportunity_score,evidence_quality:chosen?.evidence_quality,
    buy_consensus:chosen?.consensus??{votes:0,first_blocker:"no_plan",blockers:["no_plan"]}};
  if (chosen) for (const key of ["plan_id","upside_target","downside_stop","invalidation","watch_trigger",
    "watch_direction","watch_expiry_days","prerequisite","needs_new_plan","trigger_kind"]) {
    if (watch || (!key.startsWith("watch_")&&!["trigger_kind","needs_new_plan"].includes(key))) row[key]=chosen[key];
  }
  if (watch && !chosen.needs_new_plan) row.max_buy_price=chosen.fill_ceiling;
  return entryReview(row,entries[symbol],undefined,english,true,layers);
}

// The API returns a raw account, offline study archives may already include NAV.
// Never use initial capital as current equity or count hypothetical sale proceeds.
export function studyAccount(portfolio,day,reviews={}) {
  const holdings=(portfolio?.holdings??[]).map(h=>{
    const review=reviews[h.code??h.symbol];
    return {...h,lastPrice:review?.fresh&&positive(review.price)?review.price:h.lastPrice};
  });
  const marked=holdings.reduce((v,h)=>{
    const shares=h.shares??h.quantity;
    return positive(shares)&&positive(h.lastPrice)?v+shares*h.lastPrice:NaN;
  },portfolio?.cash);
  const calendar=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/New_York"});
  const daily=(portfolio?.tradeHistory??[]).filter(t=>{
    if ((t.status??"filled").toLowerCase()!=="filled") return false;
    const stamp=String(t.date??t.time??"");
    const local=/([+-]\d\d:?\d\d|Z)$/.test(stamp)&&Number.isFinite(Date.parse(stamp)) ?
      calendar.format(new Date(stamp)):stamp.slice(0,10);
    return local===day;
  }).length;
  return {market:"us",currency:"USD",cash:portfolio?.cash,holdings,
    total_equity:portfolio?.total_equity??marked,highWaterMark:portfolio?.highWaterMark,
    daily_trades:Math.max(portfolio?.daily_trades??0,daily)};
}

// Allocate once, highest score first.
export function reviewOpportunities(inputs,portfolio,policy={}) {
  const legacyStudy=policy.plan_version===OPPORTUNITY_VERSION && (policy.plan_revision??1)<3;
  const rows=inputs.map(input=>{
    const row=decide({...input,legacyStudy});
    const audit=technicalAudit(input.facts,input.stock,input.layers,input.plans);
    if(audit) row.fact_check=audit;
    return row;
  });
  if (!rows.length) return rows;
  const m=inputs[0].mandate, limits=policy.limits??{};
  const bound=k=>Math.min(m[k]??NaN,limits[k]??Infinity);
  const equity=portfolio?.total_equity,cash=portfolio?.cash;
  const peak=Math.max(equity,portfolio?.highWaterMark??0);
  const drawdown=100*(equity/peak-1);
  const limit=Math.max(limits.max_drawdown_pct??-100,m.max_drawdown_pct??-100);
  const reserve=Math.max(m.min_cash_reserve_pct,limits.min_cash_reserve_pct??0);
  const invested=positive(equity)&&Number.isFinite(cash)&&cash>=0&&cash<=equity?1-cash/equity:NaN;
  let budget=Math.min(1-invested-reserve/100,bound("max_total_position_pct")/100-invested,bound("max_cycle_turnover_pct")/100);
  let slots=Math.min(bound("max_orders_per_cycle"),bound("max_daily_trades")-(portfolio?.daily_trades??0),
    (limits.max_position_count??Infinity)-(portfolio?.holdings??[]).length);
  const cap=Math.min(bound("max_position_pct"),bound("max_order_value_pct"),limits.single_stock_max_pct??100)/100;
  const names=new Set((portfolio?.holdings??[]).map(h=>h.code??h.symbol));
  for (const row of rows.filter(r=>r.action==="BUY").sort((a,b)=>b.opportunity_score-a.opportunity_score)) {
    const normal=Math.min(row.target_weight,cap);
    const weight=Math.floor(Math.min(normal*row.buy_consensus.scale,row.risk_cap,budget)*1e6)/1e6;
    if (!(drawdown>limit+1e-9)||names.has(row.symbol)||!Number.isInteger(slots)||slots<1||!unit(weight)||weight*equity<row.max_buy_price) {
      row.action="WATCH"; row.target_weight=0; row.buy_veto=true;
      row.reason="模拟组合额度不足或已持仓";
      row.buy_consensus={...row.buy_consensus,sizing:"blocked",blockers:["portfolio_limits"],first_blocker:"portfolio_limits"};
      const chosen=row.plan_reviews.find(p=>p.plan_id===row.plan_id);
      if(chosen) chosen.consensus=row.buy_consensus;
      delete row.max_buy_price;
    } else {
      row.target_weight=weight;
      budget-=weight;
      slots--;
      names.add(row.symbol);
    }
  }
  return rows;
}
