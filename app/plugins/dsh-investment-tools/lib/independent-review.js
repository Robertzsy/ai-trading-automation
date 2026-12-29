import {entryMath} from "./round-review.js";

const keep = (row, keys) => Object.fromEntries(keys.filter(k=>row?.[k]!=null).map(k=>[k,row[k]]));
const positionKeys = ["code","symbol","market","currency","sector","industry","shares","quantity","costPrice","cost","lastPrice","lastPriceAt","price","highPrice","weight","marketValue"];
export function positionFacts(row) {
  return row ? keep(row,positionKeys) : null;
}
export function accountFacts(portfolio) {
  return {...keep(portfolio,["market","currency","cash","total_equity","highWaterMark","daily_trades","totalCapital"]),
    holdings:(portfolio?.holdings??[]).map(positionFacts)};
}

// Historical actions and free-form justifications are retained in the archive.
// Give every voter the same evidence and price coordinates, never a prior vote.
export function observationFacts(stock) {
  return {symbol:stock.symbol,analyses:stock.analyses.map(a=>({
    role:a.role, evidence:(a.evidence??[]).map(e=>keep(e,["id","source","title","claim","event_id","date","published_at","as_of"])),
    data_quality:a.data_quality,
  }))};
}
export function quoteFacts(ctx, market) {
  if (!ctx) return null;
  const result=keep(ctx,["price","time","windows","completed_bar","strategy_entry"]);
  if (market?.price===ctx.price && !market.error) {
    Object.assign(result,keep(market,["price_vs","levels","atr","gap_direction","volume_ratio_20","volume_basis"]));
  }
  if(ctx.active_plan) result.recheck_levels=keep(ctx.active_plan,["watch_direction","watch_trigger","start","watch_expiry_days"]);
  return result;
}
// Also embedded in the workflow sandbox. A passing comparison says nothing
// about evidence, timing or permission to buy.
export function priceCheck(quote,{net_ceiling,estimated_fill,fill_ceiling}) {
  if (![quote,net_ceiling,estimated_fill,fill_ceiling].every(n=>Number.isFinite(n)&&n>0)) return;
  const compare=(a,b)=>a+" "+(a<b?"<":a>b?">":"=")+" "+b;
  return {quote_vs_net_ceiling:compare(quote,net_ceiling),
    fill_vs_fill_ceiling:compare(estimated_fill,fill_ceiling),
    within_both_caps:quote<=net_ceiling && estimated_fill<=fill_ceiling};
}
export function priceScenarios(research,entries,proposals,markets) {
  return research.map(stock=>{
    const {symbol}=stock, entry=quoteFacts(entries?.[symbol],markets?.[symbol]);
    const matches=proposals.filter(p=>p.symbol===symbol);
    const plan=matches.length===1 ? keep(matches[0],["downside_stop","upside_target"]) : {};
    const math=entryMath(plan.upside_target,plan.downside_stop,entry?.price);
    return {...observationFacts(stock),entry,...plan,...math,price_check:priceCheck(entry?.price,math),
      incomplete:stock.analyses.length!==4 || !math.stop_scenario};
  });
}

export const ballotTask = "独立判断本股。给出的目标与失效价是假设坐标，不是推荐。支持这套假设时逐字复用 upside_target、downside_stop，按 fill_ceiling 限制成交上限。净盈亏比不足1.5、证据缺失或存在必要前提时不得支持。只承认适用于本股的约束。现有仓位、报价与费用以输入为准。stop_scenario 中 pct 为百分点，仓位影响由程序按最终权重计算。观点、仓位上限和风险许可由程序在投票后核对。";
export const factTasks = {
  bull:"多头研究员。只列有依据的有利变化及适用范围，缺证时如实注明。",
  bear:"空头研究员。只列有依据的不利变化及适用范围，缺证时如实注明。",
  "research-manager":"研究经理。核对证据来源、时间、口径与冲突，不给交易动作和仓位。",
  trader:"交易员。用同一20日窗口选择有依据的目标和失效位，不能倒推止损或为凑比率调整目标。若需填写 alternatives，分别写已知依据或未知。",
  "portfolio-draft":"组合经理。用同一时点的持仓、现金与授权评估增量占用和重叠风险。",
  "risk-aggressive":"核查有证据支撑的收益来源和风险预算使用。",
  "risk-neutral":"核查事实口径、缺漏与重复计算。",
  "risk-conservative":"核查失效条件、已有保护和真实敞口。",
  "risk-manager":"风险经理。独立核实已有授权、证据时效、仓位和价格约束。指出约束对应的规则或事实。",
  "portfolio-manager":"最终组合经理。只用本次证据独立投票，不猜测其他角色的意见。"
};
