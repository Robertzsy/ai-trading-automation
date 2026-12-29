// Only selected by an isolated, non-submitting US manual or closing study.
// Keep the runtime role descriptions in one place for both team and individual calls.
export const STUDY = "roles-v2";
export const ROLE_TASKS = Object.freeze({
  fundamentals_analyst: "基本面：盈利、现金流、估值中哪项改变了预期，何时兑现？没有可比预期时不得声称超预期。区别长期优势与近期催化。",
  technical_analyst: "技术：比较趋势延续和反转的量价、波动证据，给出失效位置。不能单凭超买或超卖定方向。",
  news_analyst: "新闻：区分发生、首次披露和已反映的信息。合并重复事件。区分新闻源失效与无新增消息，后者本身不利空。",
  sentiment_analyst: "情绪：资金流、拥挤度和预期差何时支持延续，何时提示反转？不能从涨跌编造资金流或重复计算技术证据。",
  bull: "多头：陈述按现价参与的最强依据、等待可能错过什么、最强反例。若仍需等待，说明现价方案哪里失败以及等待改善什么。允许证据不足。",
  bear: "空头：给出有证据的失败路径，区分核心逻辑破坏、必要前提与可通过规模管理的波动。什么证据能使你撤回反对？",
  "research-manager": "研究经理：裁决关键分歧。给出20日相对SPY的方向 direction、方向把握 confidence、证据可靠程度 evidence_quality、催化、反证和失效条件。不能平均分数，不建议动作和仓位。",
  trader: "交易员：先独立估计目标和失效依据。按同一现价与期限逐项比较正常参与、试探、等待、放弃，分别写进 alternatives 的 normal/probe/wait/pass。等待须解释改善幅度、到期和错过成本。重查旧条件，禁止无新依据反复降价或倒推目标。即使观望也保留有依据的价格方案，缺数据不编造。",
  "portfolio-draft": "组合构建经理：独立比较本股、其他合格候选和现金的用途。说明重叠暴露、风险增量和预算占用代价。输入是情景计划，不代表上游推荐。逐股独立给出行动。",
  "risk-aggressive": "激进风险分析师：给出满足硬限制的最佳参与方案、错过催化的代价、最强反例和退出条件。没有合格方案时指出具体障碍。",
  "risk-conservative": "保守风险分析师：核查跳空、重叠、流动性与已有保护。区分小仓可承担的损失和无法通过缩仓解决的事实。",
  "risk-neutral": "中立风险分析师：按同周期同预算比较参与、等待的成本与损失，去除重复风险，明确首选及改变选择的证据，不机械折中。",
  "risk-manager": "风险经理：逐股审查四项覆盖、行情时效、退出路径、收益风险和组合限额。区别否决、需确认和可限额承担。有风险空间也要独立给出是否支持现价买入的理由。保留获批上限和最强反证。",
  "portfolio-manager": "最终组合经理：从现价方案、硬限制、反证和机会成本独立复核。说明决定行动的事实。不得突破风险否决、提高已批上限或按票数改变判断。",
});

const preferences = {
  conservative: "重点解释等待确认能换来的稳定性及期限。",
  neutral: "同等比较立即参与和等待的代价。",
  aggressive: "额外评估早期机会与在限额内可承担的次要不确定性。",
};

export function studyBallotInstructions(profile) {
  const prefs = preferences[profile] ?? preferences.neutral;
  const ballot = "confidence 只评估自己的行动。entry_status 用 support 表示现在支持，reserve 表示仅偏好等待且无前提，pending 表示必须先等条件，veto 表示明确反对。reserve 须 buy_veto=false，pending 或 veto 须为 true。未来备选价只填 optional_review_price。必要触发价用 watch_trigger，方向 watch_direction 为 above 或 below，同时给 watch_expiry_days 有效交易日、invalidation 失效条件和 prerequisite 前提。非价格前提也要写明。每张 BUY 都须有本股证据、上限、目标、失效价和正常权重。";
  return prefs+ballot;
}

export function studyInstructions(profile) {
  const shared = "以20个交易日为主，5日判断时机，60日作背景。正反观点同一证据标准，说明最强反证和失效条件。同源事件只计一次。不得虚构事实、价格或概率。不设买入数或现金使用指标。";
  const base = "只判断20日相对SPY方向，confidence 表示方向把握，evidence_quality 表示来源、时效和完整性（均0到1）。在 summary 写明5日时机、20日判断及失效条件。中性用 neutral_reason 区分 missing 缺资料、offsetting 多空抵消、immaterial 影响小。";
  const rules = {};
  for (const [role, task] of Object.entries(ROLE_TASKS)) {
    const voting = ["trader","portfolio-draft","risk-manager","portfolio-manager"].includes(role);
    const holding = ["portfolio-draft","risk-manager","portfolio-manager"].includes(role)
      ? "持仓专项单独核查原始逻辑、风险变化和维持或退出的依据，只给 HOLD 或 SELL，不允许加仓。" : "";
    rules[role] = [shared, task, holding, role.endsWith("_analyst") ? base : "",
      voting ? studyBallotInstructions(profile) : role.startsWith("risk-") ? "approved 只评价方案，不能替代个股买入票。" : ""].join("");
  }
  rules.team = shared + base + Object.entries(ROLE_TASKS).filter(([k]) => k.endsWith("_analyst")).map(([,t]) => t).join("");
  return rules;
}

// The baseline schemas are deliberately untouched. A v2 ballot must describe its own action.
export function studySchemas(original) {
  const schemas = structuredClone(original);
  const text = {type:"string"};
  const choices = (...values) => ({type:"string",enum:values});
  // Numeric ranges are checked per symbol. The workflow SDK only accepts a JSON Schema subset.
  const score = {type:"number"};
  const base = schemas.baseResearch;
  Object.assign(base.properties, {evidence_quality:score, neutral_reason:choices("missing","offsetting","immaterial")});
  base.required.push("evidence_quality");
  Object.assign(schemas.researchManager.properties, {
    direction:choices("bullish","neutral","bearish"), evidence_quality:score,
  });
  schemas.researchManager.required.push("direction","evidence_quality");
  for (const decision of new Set([schemas.trader, ...["portfolio","riskManager","finalDecision"].map(k => schemas[k].properties.decisions.items)])) {
    Object.assign(decision.properties, {
      entry_status:choices("support","reserve","pending","veto"),
      watch_direction:choices("above","below"), optional_review_price:{type:"number"},
      prerequisite:text, invalidation:text,
    });
  }
  // The trader and the other ballots normally share a schema by reference.
  schemas.trader = structuredClone(schemas.trader);
  schemas.trader.properties.alternatives = {type:"object", additionalProperties:false,
    properties:{normal:text,probe:text,wait:text,pass:text}, required:["normal","probe","wait","pass"]};
  schemas.trader.required.push("alternatives");
  return schemas;
}

const select = (obj, keys) => Object.fromEntries(keys.filter(k => obj?.[k] != null).map(k => [k,obj[k]]));
const priceFields = ["symbol","max_buy_price","downside_stop","upside_target","evidence_ids","invalidation","prerequisite"];
const facts = analyses => (analyses ?? []).map(row => select(row, ["role","summary","risks","evidence","data_quality","stance"]));

export function scenarioInputs(research, entries, proposals) {
  return research.map(({symbol,analyses}) => {
    const plan = proposals.find(row => row.symbol === symbol);
    const sources = new Set();
    const items = facts(analyses).map(item => ({...item,evidence:(item.evidence ?? []).map(e => {
      const key = JSON.stringify([e.source,e.event_id ?? e.claim]);
      if (sources.has(key)) return {id:e.id, same_source:true};
      sources.add(key);
      return e;
    })}));
    return {symbol, entry:entries?.[symbol], facts:items, ...select(plan, priceFields),
      incomplete:analyses?.length !== 4 || !plan};
  });
}

export function finalConstraints(risk) {
  return {limits:(risk?.manager?.decisions ?? []).map(row => ({
    ...select(row,priceFields), approved:row.action === "BUY" && !row.buy_veto && !row.advisory_only,
    ceiling_weight:row.action === "BUY" ? row.target_weight : 0,
    risk_reason:row.reason,
  })), risks:(risk?.views ?? []).map(view => select(view, ["role","assessment","adjustments","evidence_ids"]))};
}

export function studyBallotIssues(row, evidence) {
  if (!row) return ["missing_vote"];
  if (row.action === "BUY") {
    const valid = row.entry_status === "support" && !row.buy_veto && !row.prerequisite?.trim() &&
      row.watch_trigger == null && row.watch_expiry_days == null && row.watch_direction == null;
    return [
      ...(!valid ? ["conditional_buy"] : []),
      ...(!row.evidence_ids?.length || row.evidence_ids.some(id => !evidence.has(id)) ? ["unverified_evidence"] : []),
      ...(![row.max_buy_price,row.downside_stop,row.upside_target].every(n => Number.isFinite(n) && n > 0)
        ? ["incomplete_plan"] : []),
    ];
  }
  return row.entry_status === "reserve" && row.buy_veto === false && !row.prerequisite?.trim() &&
    row.watch_direction == null && row.watch_trigger == null && row.watch_expiry_days == null &&
    ["HOLD","WATCH"].includes(row.action) ? [] : [row.entry_status === "pending" ? "pending_condition" : "veto"];
}
