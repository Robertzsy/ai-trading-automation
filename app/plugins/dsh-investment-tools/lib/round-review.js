// Scheduled paper research. Triggers are inputs to a fresh decision, never standing orders.
const positive = n => Number.isFinite(n) && n > 0;
const round = n => Math.round(n * 10000) / 10000;

export function entryContext(symbol, packet, candidate) {
  const quote = packet?.snapshot?.realtime;
  const price = quote?.price;
  if (!positive(price) || !quote.time || packet.symbol !== symbol || packet.snapshot.ok === false) return null;
  const date = String(quote.time).slice(0, 10);
  // Today's unfinished daily bar cannot be used as prior support/resistance.
  const bars = (packet.history?.data ?? []).filter(b => b.date && b.date < date &&
    positive(b.low) && positive(b.high) && b.low <= b.high).slice(-20);
  const windows = [];
  for (const days of [5, 20]) {
    if (bars.length < days) continue;
    const slice = bars.slice(-days);
    const low = Math.min(...slice.map(b => b.low)), high = Math.max(...slice.map(b => b.high));
    windows.push({days, low, high, through:slice.at(-1).date,
      range_reward_risk: low < price && price < high ? round((high-price)/(price-low)) : null});
  }
  const prior = candidate?.previous_review;
  const plan = prior?.watch;
  const stop = plan?.downside_stop, target = plan?.upside_target;
  const active = positive(stop) && positive(target) && price > stop && price < target;
  const completed = (packet.history?.data ?? []).filter(b=>b.date && b.date < date).slice(-21);
  const recent = completed.at(-1);
  const volume = completed.length === 21 && completed.every(b=>positive(b.volume))
    ? round(recent.volume*20/completed.slice(0,-1).reduce((sum,b)=>sum+b.volume,0)) : null;
  return {price, time:quote.time, windows, previous:prior ?? null,
    ...(candidate?.strategy_entry ? {strategy_entry:candidate.strategy_entry} : {}),
    trigger_id:candidate?.trigger_id, active_plan:candidate?.watch_plan, exit_review:candidate?.exit_review,
    completed_bar:recent ? {date:recent.date,close:recent.close,volume_ratio_20:volume} : null,
    net_prior_ceiling:active ? netCeiling(target,stop) : null,
    recheck:candidate?.recheck_reason || null,
    prior_reward_risk:active ? round((target-price)/(price-stop)) : null,
    prior_entry_ceiling:active ? round((target+1.5*stop)/2.5) : null};
}

// US paper fills use zero commission and 10 bp slippage per side. Keep the
// ceiling on quotes separate from the broker limit on rounded fills.
// Self-contained for the isolated workflow script. Mirror trading/prices.py.
export function entryMath(target, stop, quote, weight) {
  const cents = value => {
    // At exact half cents Python rounds to even, toFixed rounds up.
    if (Number.isInteger(value * 8) && (value * 8) % 4 === 1) return Math.floor(value * 100);
    return Math.round(Number(value.toFixed(2)) * 100);
  };
  const paid = Number.isFinite(quote) && quote > 0 ? cents(quote * 1.001) : null;
  const result = {estimated_fill: paid ? paid / 100 : null, net_ceiling:null, fill_ceiling:null, net_reward_risk:null};
  if (![target,stop].every(Number.isFinite) || stop <= 0 || target <= stop) return result;
  const gain = cents(target * .999), loss = cents(stop * .999);
  // All percentages below are percentage points. The input weight is a fraction.
  // This is a stop scenario, not a probability-weighted loss or a guaranteed fill.
  if (paid > loss && loss > 0 && stop < quote && quote < target && gain > paid) {
    const pct = fraction => Math.round(fraction * 1e8) / 1e6;
    const gross = (quote - stop) / quote, net = (paid - loss) / paid;
    result.stop_scenario = {
      quote, stop, stop_fill:loss/100, price_loss_pct:pct(gross), net_loss_pct:pct(net),
      net_gain_pct:pct((gain-paid)/paid),
      ...(Number.isFinite(weight) && weight > 0 && weight <= 1 ? {
        weight, account_loss_pct:pct(gross*weight), net_account_loss_pct:pct(net*weight)
      } : {})
    };
  }
  const cap = Math.floor((2 * gain + 3 * loss) / 5);
  if (!Number.isSafeInteger(cap) || cap <= loss || cap <= stop * 100) return result;
  result.fill_ceiling = cap / 100;
  let ticks = Math.floor(cap / 1.001);
  if (cents((ticks + 1) / 100 * 1.001) <= cap) ticks++;
  result.net_ceiling = ticks / 100;
  if (paid > loss && quote > stop) result.net_reward_risk = Math.round((gain-paid)/(paid-loss)*10000)/10000;
  return result;
}

export function netCeiling(target,stop) {
  return entryMath(target,stop).net_ceiling;
}

// Attach only after the final probe haircut, portfolio caps and vetoes.
export function decisionDiagnostics(row, context) {
  const price=context?.price, stop=row.downside_stop, target=row.upside_target;
  const math=entryMath(target,stop,price,row.action==="BUY" ? row.target_weight : undefined);
  const review={...row.entry_review};
  delete review.stop_scenario;
  if (math.stop_scenario) review.stop_scenario={...math.stop_scenario,target};
  if (positive(price) && positive(target) && positive(stop)) {
    Object.assign(review,{price,net_reward_risk:math.net_reward_risk,net_ceiling:math.net_ceiling});
  }
  return Object.keys(review).length ? {...row,entry_review:review} : row;
}

function eventConflict(row,time) {
  if (!row || !time) return false;
  const day = String(time).slice(0,10), event = row.future_event_date;
  if (event && (!/^\d{4}-\d\d-\d\d$/.test(event) || !Number.isFinite(Date.parse(event)) ||
      new Date(event).toISOString().slice(0,10)!==event || event<=day)) return true;
  const reason = String(row.reason ?? "");
  for (const match of reason.matchAll(/(?:等待|等到|等至|预计|将于|有望|即将|未来|expected|awaiting)[^。；\n]{0,18}?(20\d\d)(?:年|[-/])(?:(\d{1,2})(?:月|[-/])?|([初中末底]))/gi)) {
    const month = Number(match[2] || ({初:3,中:7,末:12,底:12})[match[3]]);
    if (month<1 || month>12 || match[1]+"-"+String(month).padStart(2,"0") < day.slice(0,7)) return true;
  }
  return false;
}

export function entryReview(decision, context, proposal, english = false, scheduled = false, layers = []) {
  const result = {...decision};
  if (result.action === "WATCH" && proposal?.action === "WATCH" &&
      !positive(result.watch_trigger) && positive(proposal.watch_trigger) && positive(proposal.watch_expiry_days)) {
    // Keep a coherent plan from one source. Never graft a new stop onto an old trigger.
    for (const k of ["watch_direction","invalidation","prerequisite"]) {
      delete result[k];
      if (proposal[k]) result[k] = proposal[k];
    }
    for (const k of ["watch_trigger","watch_expiry_days","max_buy_price","upside_target","downside_stop"]) {
      delete result[k];
      if (positive(proposal[k])) result[k] = proposal[k];
    }
  }
  const diagnostic = {};
  if (scheduled) {
    const target = result.upside_target, stop = result.downside_stop, price = context?.price;
    const prices = entryMath(target,stop,price);
    const ceiling = prices.net_ceiling;
    const plan = context?.active_plan;
    const bar = context?.completed_bar;
    const breakout = plan?.watch_direction === "above";
    const barConfirmed = breakout && bar?.close >= plan.watch_trigger && bar.volume_ratio_20 >= 1 &&
      String(bar.date) >= String(plan.start).slice(0,10) && price >= plan.watch_trigger;
    const dateConflict = [proposal,...layers.flatMap(rows=>(rows ?? []).filter(r=>r.symbol===result.symbol))]
      .some(row=>eventConflict(row,context?.time));
    Object.assign(diagnostic,{...prices,trigger_id:context?.trigger_id,
      ...(positive(result.watch_trigger) ? {trigger_net_reward_risk:entryMath(target,stop,result.watch_trigger).net_reward_risk} : {}),
      setup:breakout ? "breakout" : plan?.watch_direction==="below" ? "pullback" : context?.exit_review ? "exit_review" : undefined,
      ...(breakout ? {volume_ratio_20:bar?.volume_ratio_20,confirmed:barConfirmed} : {}),
      ...(dateConflict ? {event_conflict:true} : {})});
    if (result.action === "BUY") {
      const code = dateConflict ? "event_date" : breakout && !barConfirmed ? "breakout_unconfirmed"
        : !ceiling || ceiling<=stop || price>ceiling || prices.estimated_fill>prices.fill_ceiling ? "net_reward_risk" : null;
      if (code) {
        const reason = {event_date:"未来事件日期冲突",breakout_unconfirmed:"突破缺少收盘或成交量确认",net_reward_risk:"计入双边滑点后的收益风险不足"}[code];
        result.action="WATCH";
        result.target_weight=0;
        result.confidence=0;
        result.reason=english ? "Entry withheld: "+code : "复核后观望。"+reason+"。";
        result.buy_consensus={...result.buy_consensus,first_blocker:code,blockers:[code]};
      } else result.max_buy_price = Math.min(result.max_buy_price,prices.fill_ceiling);
    }
  }
  const cost = scheduled ? diagnostic.estimated_fill : context?.price;
  if (result.action === "BUY" && (!positive(context?.price) || !positive(result.max_buy_price) || cost > result.max_buy_price ||
      context.price <= result.downside_stop)) {
    const code = !positive(context?.price) ? "quote_missing" : cost > result.max_buy_price ? "above_ceiling" : "below_stop";
    return {symbol:result.symbol,action:"WATCH",target_weight:0,confidence:0,evidence_ids:[],
      entry_review:{...diagnostic,price:context?.price, time:context?.time, max_buy_price:result.max_buy_price, downside_stop:result.downside_stop},
      ...(result.buy_consensus ? {buy_consensus:{...result.buy_consensus, first_blocker:code, blockers:[code]}} : {}),
      reason:english ? "No verifiable quote within the approved entry range." : "无可核实的当前报价或现价不在获批入场区间内。"};
  }
  if (context) result.entry_review = {...diagnostic,price:context.price,time:context.time,recheck:context.recheck,
    prior_reward_risk:context.prior_reward_risk,prior_cycle:context.previous?.cycle};
  return result;
}

export function holdingContext(holdings, targets, audit) {
  const rows = [];
  for (const [symbol,h] of Object.entries(holdings)) {
    const shares = h.shares ?? h.quantity;
    if (targets.includes(symbol) || !positive(shares)) continue;
    const quote = audit.holding_reviews?.[symbol] ?? {};
    const cost = h.costPrice ?? h.cost, price = quote.price;
    rows.push({symbol, shares, cost, price, time:quote.time, fresh:quote.fresh === true,
      return_pct:positive(cost) && positive(price) ? round((price/cost-1)*100) : null,
      high:h.highPrice, previous:quote.previous ?? {}});
  }
  return rows;
}

export function reviewHoldings(positions, draft, risk, final, threshold, english = false) {
  return positions.map(position => {
    const {symbol, price, time, shares, fresh} = position;
    const chain = [draft?.decisions, risk?.manager?.decisions, final].map(rows =>
      (rows ?? []).filter(row => row.symbol === symbol));
    const rows = chain.map(group => group.length === 1 ? group[0] : null);
    const review = {price, time, shares, fresh, actions:rows.map(row => row?.action ?? "missing")};
    const conflict = rows.some(row=>eventConflict(row,time));
    const approved = !conflict && fresh && positive(price) && time && rows.every(row =>
      row?.action === "SELL" && !row.advisory_only && !row.forced_deployment &&
      Number.isFinite(row.target_weight) && row.target_weight >= 0 && row.target_weight < 1 &&
      Number.isFinite(row.confidence) && row.confidence >= threshold && row.confidence <= 1 &&
      typeof row.reason === "string" && row.reason.trim());
    // No averaging, promotion from an isolated SELL, or BUY on a holding-only review.
    const exit = rows.findLast(row => row?.action === "SELL");
    const weight = approved ? Math.max(...rows.map(row => row.target_weight)) : 0;
    review.disposition = approved ? (weight>0 ? "reduce" : "exit") : "hold";
    if (conflict) review.blocker = "event_date";
    const reason = conflict ? (english ? "Conflicting catalyst dates. Recheck before selling." : "催化日期冲突，主动卖出暂缓，需重新核实。") : approved ? rows[2].reason : exit
      ? (english ? "Exit pending fresh review. " : "减仓意见待重新复核。") + exit.reason
      : rows[2]?.action === "HOLD" && rows[2].reason || (english ? "Hold pending complete review." : "持仓复核未达成有效减仓共识，保持仓位。");
    return {symbol, action:approved ? "SELL" : "HOLD", holding_review:review,
      target_weight:weight,
      confidence:approved ? Math.min(...rows.map(row => row.confidence)) : 0,
      reason:reason.slice(0, 800), evidence_ids:[]};
  });
}
