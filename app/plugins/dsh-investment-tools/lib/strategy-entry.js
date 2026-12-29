import {entryMath, entryReview} from "./round-review.js";

export const SIX_US = "six-us-v1";
const names = {A:"回撤修复", B:"趋势延续", C:"财报事件", D:"估值修复", E:"行业轮动", F:"质量改善"};
const finite = Number.isFinite;
const clamp = n=>Math.max(0, Math.min(1,n));
const round = n=>Math.round(n*1e6)/1e6;

export const strategyTask = `美股模拟账户。strategy_entry 是上一完整交易日数据生成的待验证假设。A 回撤修复、B 趋势、C 财报、D 估值、E 行业轮动、F 质量改善。程序计算价格、盈亏比、仓位并检查硬风控。
对每只新候选独立核查已披露财报、事件、异常波动、时效和数据冲突。引用该股已有 evidence_ids，不得跨股借用或自创。reason 写明事实与判断。action 是独立意见，未持有时用 BUY 或 WATCH，target_weight 填 0 留给程序计算。
entry_status 只选一个。support 表示支持入场。reserve 表示个人倾向观望但没有必须先解决的障碍，可选的后续观察点写入 watch_note。pending 表示有尚未满足的必要前提，在 reason 写清依据和解除条件。veto 表示明确反对，写清具体反证。区分偏好的更优价格与入场必要条件，不能将所有策略统一附加放量突破要求。
strategy_effect 填 neutral（没有实质修正）、reduce（有事实支持的可控风险，缩小仓位）或 invalidate（假设失效，配合 veto）。不能把明确阻碍写成普通观望。原持仓单独复核，HOLD 配 reserve，只有当前明确建议减仓或清仓才用 SELL 配 support。`;

// The cloned trader schema is also the item schema for the three managers.
// A role supplies one disposition. Only the adapter derives the legacy veto.
export function configureStrategySchema(schema) {
  const fields = schema.properties;
  const keep = [...schema.required, "entry_status", "future_event_date"];
  schema.properties = Object.fromEntries(keep.map(key => [key, fields[key]]));
  schema.properties.strategy_effect = {type:"string", enum:["neutral","reduce","invalidate"]};
  schema.properties.watch_note = {type:"string"};
  schema.required.push("strategy_effect", "entry_status");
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
    const blocked = !["support","reserve"].includes(row.entry_status) ||
      row.strategy_effect === "invalidate" || row.buy_veto === true || row.advisory_only === true ||
      row.forced_deployment === true || Boolean(row.prerequisite?.trim());
    const vote = {...row, buy_veto:blocked};
    if (held.includes(row.symbol) && row.action === "SELL" && (blocked || row.entry_status !== "support"))
      vote.advisory_only = true;
    return vote;
  };
  const first = await collect(required, false);
  if (single) return first && adapt(first);
  const accepted = new Map();
  const duplicates = [];
  const merge = (response, requested) => {
    for (const symbol of requested) {
      const rows = (response?.decisions ?? []).filter(r => r?.symbol === symbol);
      if (rows.length > 1) duplicates.push(symbol);
      if (rows.length === 1 && (held.includes(symbol) ? ["HOLD","SELL"] : ["BUY","WATCH","SELL","HOLD"]).includes(rows[0].action))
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
      (reduced?(english?" · reduced":" · 证据降仓"):"")+" · "+plan.day,
    buy_consensus:{...review,first_blocker:null,blockers:[]}};
  const checked=entryReview(row,context,views[0],english,true,layers.slice(1));
  return {...checked,strategy_entry:{...meta,blocker:checked.buy_consensus.first_blocker}};
}
