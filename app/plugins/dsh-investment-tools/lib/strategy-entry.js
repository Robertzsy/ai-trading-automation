import {entryMath, entryReview} from "./round-review.js";

export const SIX_US = "six-us-v1";
const names = {A:"回撤修复", B:"趋势延续", C:"财报事件", D:"估值修复", E:"行业轮动", F:"质量改善"};
const finite = Number.isFinite;
const clamp = n=>Math.max(0, Math.min(1,n));
const round = n=>Math.round(n*1e6)/1e6;

// Only the six-strategy model sees intent. One choice determines both the
// legacy action and its size adjustment. No text parsing or inferred vetoes.
export function configureStrategySchemas(schemas) {
  const {symbol,confidence,reason,evidence_ids,target_weight} = schemas.trader.properties;
  const entries = ["normal","probe","reserve","wait","veto"];
  const ballot = {
    type:"object", additionalProperties:false,
    required:["symbol","intent","target_weight","confidence","reason","evidence_ids"],
    properties:{symbol,intent:{type:"string",enum:[...entries,"hold","sell"]},target_weight,
      confidence,reason,evidence_ids,watch_note:{type:"string"},future_event_date:{type:"string"}},
  };
  for (const manager of [schemas.portfolio,schemas.riskManager,schemas.finalDecision])
    manager.properties.decisions.items = ballot;
  // A trader only sees a new candidate. Only managers can size a sale.
  schemas.trader = {...ballot,properties:{...ballot.properties,
    intent:{type:"string",enum:entries},target_weight:{type:"number",enum:[0]}}};
}

// Serialized into the isolated workflow worker. Do not reference module scope.
export async function strategyAgent(ask, prompt, options, roster) {
  const label = options.label;
  const single = label.endsWith(":trader");
  if (!single && !["portfolio-draft","risk-manager","portfolio-manager"].includes(label))
    return ask(prompt, options);
  const candidates = single ? [label.split(":")[0]] : roster.candidates;
  const held = single ? [] : roster.held;
  const required = [...candidates, ...held];
  const choices = {
    normal:["BUY","support","neutral"], probe:["BUY","support","reduce"],
    reserve:["WATCH","reserve","neutral"], wait:["WATCH","pending","neutral"],
    veto:["WATCH","veto","invalidate"], hold:["HOLD","reserve","neutral"],
    sell:["SELL","support","neutral"],
  };
  const validIntent = row => typeof row.intent==="string" && Object.hasOwn(choices,row.intent) &&
    held.includes(row.symbol) === ["hold","sell"].includes(row.intent);
  const collect = async (symbols, retry) => {
    const rows = symbols.filter(s => candidates.includes(s));
    const positions = symbols.filter(s => held.includes(s));
    const ids = rows.map(s => [s, roster.ids[s] ?? []]);
    const instruction = single ? "只返回本股的一条意见。" :
      (retry ? "只补答以下缺项，已完成的股票不用重答。" : "逐股返回完整清单，持仓与新候选都要覆盖。") +
      "新候选 " + JSON.stringify(rows) + "，原持仓 " + JSON.stringify(positions) +
      "。decisions 共 " + symbols.length + " 条，每个代码恰好一条，不得另加标的。";
    return ask(prompt + "\n" + instruction + " 新候选可引用的本股证据 ID " + JSON.stringify(ids), options);
  };
  const adapt = row => {
    if (roster.useIntent) {
      const [action,entry_status,strategy_effect] = choices[row.intent];
      row = {...row,action,entry_status,strategy_effect,target_weight:action==="SELL" ? row.target_weight : 0};
    }
    const blocked = !["support","reserve"].includes(row.entry_status) ||
      row.strategy_effect === "invalidate" || row.buy_veto === true || row.advisory_only === true ||
      row.forced_deployment === true || Boolean(row.prerequisite?.trim());
    const vote = {...row, buy_veto:blocked};
    if (held.includes(row.symbol) && row.action === "SELL" && (blocked || row.entry_status !== "support"))
      vote.advisory_only = true;
    return vote;
  };
  const first = await collect(required, false);
  if (single) {
    if (!first || first.symbol!==candidates[0] || (roster.useIntent && !validIntent(first))) return null;
    return adapt(first);
  }
  const accepted = new Map();
  const duplicates = [];
  const merge = (response, requested) => {
    for (const symbol of requested) {
      const rows = (response?.decisions ?? []).filter(r => r?.symbol === symbol);
      if (rows.length > 1) duplicates.push(symbol);
      if (rows.length === 1 && (roster.useIntent ? validIntent(rows[0]) :
          (held.includes(symbol) ? ["HOLD","SELL"] : ["BUY","WATCH","SELL","HOLD"]).includes(rows[0].action)))
        accepted.set(symbol, adapt(rows[0]));
    }
  };
  merge(first, required);
  // A duplicate may hide a veto. Never choose one, or replace an existing vote.
  const requested = required.filter(s => !accepted.has(s) && !duplicates.includes(s));
  const second = requested.length ? await collect(requested, true) : null;
  if (!first && !second) return null;
  merge(second, requested);
  const missing = required.filter(s => !accepted.has(s));
  return {...(first ?? second), decisions:required.filter(s => accepted.has(s)).map(s => accepted.get(s)),
    strategy_coverage:{requested, missing, duplicates, repaired:requested.filter(s => accepted.has(s))}};
}

export function strategyScenarios(research, entries, observations) {
  return research.map(stock=>{
    const entry=entries[stock.symbol], plan=entry?.strategy_entry;
    const prices=entryMath(plan?.target,plan?.stop,entry?.price);
    return {...observations(stock), entry, ...prices,
      upside_target:plan?.target, downside_stop:plan?.stop, incomplete:stock.analyses.length!==4};
  });
}

// Fresh decisions only. Coordinates and portfolio sizing never come from model votes.
export function strategyDecision({stock, candidate, context, layers, policy, held, english=false}) {
  const {symbol,analyses}=stock;
  const plan=candidate?.strategy_entry, signals=plan?.signals ?? [];
  const arms=signals.map(s=>s.arm);
  const meta={version:SIX_US, arms, day:plan?.day, signals, industry:plan?.industry, profile:policy.profile};
  const chain=layers.map(rows=>rows.filter(r=>r.symbol===symbol));
  const views=chain.map(rows=>rows[0]);
  const roles = ["trader","draft","risk","final"];
  const roleNames = english ? roles : ["个股交易员","组合草案","风险复核","最终决策"];
  const review={source:SIX_US,profile:policy.profile, votes:null,
    actions:Object.fromEntries(roles.map((key,i)=>[key, views[i]?.action]))};
  if (views.some(v=>v?.intent))
    review.intents=Object.fromEntries(roles.map((key,i)=>[key,views[i]?.intent ?? null]));
  const watch=(code,why)=>({symbol, action:"WATCH", target_weight:0, confidence:0,
    reason:english ? "Strategy review: "+code+(review.blocked_by ? " ("+review.blocked_by+")" : "") : "策略复核观望。"+why, evidence_ids:meta.evidence_ids??[],
    strategy_entry:{...meta,blocker:code}, buy_consensus:{...review,first_blocker:code,blockers:[code]}});
  if (!plan || plan.symbol!==symbol || plan.version!==SIX_US || !signals.length || new Set(arms).size!==arms.length ||
      signals.some(s=>!Object.hasOwn(names,s.arm) || !finite(s.strength) || clamp(s.strength)!==s.strength))
    return watch("no_signal","六策略均无可核验的新信号。");
  if (held || !candidate.research_selected || candidate.excluded_reason ||
      ![candidate.quant_score,candidate.research_score].every(n=>finite(n)&&n>=55))
    return watch("ineligible","已持有或未通过选股门槛。");
  if (!context || !(context.price>0) || !finite(context.price) || !context.time ||
      context.completed_bar?.date!==plan.day || !(plan.day<String(context.time).slice(0,10)) ||
      !finite(context.completed_bar.close) || Math.abs(context.completed_bar.close/plan.reference-1)>.005 ||
      ![plan.vol,plan.reference,plan.stop,plan.target].every(finite) || plan.vol<0 ||
      !(plan.stop>0 && plan.reference>plan.stop && plan.target>plan.reference))
    return watch("stale_signal","行情与策略基准日或价格不一致。");
  if (analyses.length!==4 || new Set(analyses.map(a=>a.role)).size!==4 || chain.length!==4 ||
      chain.some(rows=>rows.length!==1 || !["BUY","WATCH","HOLD","SELL"].includes(rows[0].action)))
    return watch("incomplete_review","研究资料或复核结果缺失、重复。");
  const ids=new Set(analyses.flatMap(a=>(a.evidence??[]).filter(e=>e?.source && e.claim && e.id).map(e=>e.id)));
  const cited=views.filter(v=>v.evidence_ids?.length);
  if (!cited.length || !views[0].evidence_ids?.length ||
      cited.some(v=>!Array.isArray(v.evidence_ids) || v.evidence_ids.some(id=>!ids.has(id))))
    return watch("invalid_evidence","缺少可核验的本股证据。");
  meta.evidence_ids=[...new Set(cited.flatMap(v=>v.evidence_ids))].slice(0,30);
  const index = views.findIndex(v=>v.action==="SELL" || v.buy_veto || v.advisory_only || v.forced_deployment ||
      v.strategy_effect==="invalidate" || ["pending","veto"].includes(v.entry_status) || v.prerequisite?.trim());
  if (index !== -1) {
    const objection = views[index];
    review.blocked_by = roles[index];
    review.blocked_reason = String(objection.prerequisite || objection.reason || "").trim().slice(0,350);
    const cause = objection.entry_status==="pending" || objection.prerequisite?.trim()
      ? "必要条件未满足" : objection.advisory_only ? "意见仅供参考" : "未通过入场复核";
    return watch("contraindication",roleNames[index]+"认为"+cause+"。"+review.blocked_reason);
  }
  if (views.some(v=>!["neutral","reduce"].includes(v.strategy_effect) ||
      !["support","reserve"].includes(v.entry_status) || v.buy_veto!==false))
    return watch("missing_assessment","缺少策略证据复核。");
  const reduced=views.some(v=>v.strategy_effect==="reduce");
  const delegated=views.every(v=>v.intent==="reserve");
  meta.reduced=reduced;
  const ref=plan.reference;
  const breakout=signals.some(s=>s.branch==="breakout");
  if (breakout && (!(plan.volume_ratio>=1) || !(context.price>=plan.facts?.prior_high)))
    return watch("breakout_unconfirmed","突破缺少放量确认或已失守。");
  if (arms.length===1 && arms.includes("A") && context.price<ref)
    return watch("falling","回撤尚未企稳。");
  const math=entryMath(plan.target,plan.stop,context.price);
  if (!(math.net_reward_risk>=1.5 && math.estimated_fill<=math.fill_ceiling && math.stop_scenario))
    return watch("net_reward_risk","现价超出有效区间或扣除滑点后盈亏比低于 1.5。");
  const limits=policy.limits;
  const size={conservative:.55,neutral:.8,aggressive:1}[policy.profile];
  const strength=Math.max(...signals.map(s=>s.strength));
  const overlap=Math.min(1,(arms.length-1)/2);
  // A deterministic evidence score on [0,1], not a win probability.
  const confidence=round(clamp(.50+.14*strength+.12*clamp(candidate.quant_score/100)+.10*overlap));
  if (!size || !(confidence>=Math.max(policy.preset?.min_confidence??0,limits?.min_confidence??.65)))
    return watch("score_floor","策略强度未达到预设门槛。");
  const cap=Math.min(limits.single_stock_max_pct??8,limits.max_position_pct??8,limits.max_order_value_pct??8)/100;
  const weight=round(Math.min(cap*size*(.45+.30*strength+.25*overlap)*Math.min(1,.025/Math.max(.005,plan.vol)),
    .003*size/(math.stop_scenario.net_loss_pct/100))*(reduced ? .5 : 1));
  if (!finite(weight) || weight<=0 || weight>1) return watch("budget","无可用风险预算。");
  Object.assign(meta,{strength,overlap,reference:ref,vol:plan.vol});
  const row={symbol,action:"BUY",confidence,target_weight:weight,downside_stop:plan.stop,upside_target:plan.target,
    max_buy_price:math.fill_ceiling, evidence_ids:meta.evidence_ids,
    reason:(english?"Quant entry ":"量化入场 ")+arms.map(a=>english?a:a+names[a]).join("+")+
      (reduced?(english?" · half-size probe":" · 小仓试探（基准的 50%）"):
        delegated?(english?" · all roles deferred":" · 四层均交由量化判断"):"")+" · "+plan.day,
    buy_consensus:{...review,first_blocker:null,blockers:[]}};
  const checked=entryReview(row,context,views[0],english,true,layers.slice(1));
  return {...checked,strategy_entry:{...meta,blocker:checked.buy_consensus.first_blocker}};
}
