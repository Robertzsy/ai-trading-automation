import { accountFacts, ballotTask, factTasks, observationFacts, positionFacts, priceScenarios, quoteFacts } from "./independent-review.js";
import { PLAN_VERSION, marketFacts, planSchemas, planScripts, researchPacket, planInstructions, blindInput, riskLimits, decidePlans } from "./plan-review.js";
import { OPPORTUNITY_VERSION, opportunitySchemas, opportunityPacket, opportunityInstructions, checkedPlans, reviewOpportunities, prefilter, studyAccount } from "./opportunity-review.js";
import { boundedScript, roleLimit, stageSample, researchSerial } from "./stock-serial.js";
import { ROLE_TASKS, STUDY, studyInstructions, studyBallotInstructions, studySchemas, studyBallotIssues } from "./role-study.js";
import { entryContext, entryReview, decisionDiagnostics, holdingContext, reviewHoldings } from "./round-review.js";
import { SIX_US, configureStrategySchemas, strategyAgent, strategyDecision, strategyScenarios } from "./strategy-entry.js";
import { analystSchemas, strategyFacts, strategyScorecard, strategySkill } from "./strategy-skill.js";
import {message,setInvocationLanguage} from "./copy.js";
/** Fixed, DSH-native multi-role investment analysis workflow. */

import { assertObjectJsonSchema } from "@deepseek-ai/dsh-tools";
import { collectResearchPackets, cacheWorkflowScripts } from "./analysis-cache.js";
import { evidenceInstructions } from "./research-roles.js";
import { installAnalysisMeter } from "./analysis-meter.js";
import { ResearchGateway, installResearchPolicy, evidenceIndex } from "./research-policy.js";
import { analysisSummary, uniformScript, validateStage } from "./research-contract.js";
import { BRIEF_FORMAT, briefWorkflowScripts, briefSchema, briefContext } from "./research-briefs.js";
import { THINKING_POLICY, installResearchThinking } from "./research-thinking.js";
import { singleRoundAttempt, installCoordinatorGuard, saveCheckpoint, saveRunState } from "./round-recovery.js";

const MARKETS = new Set(["cn", "hk", "us", "etf"]);
const STAGES = ["base_research", "research_debate", "portfolio_draft", "risk_review", "final_decision"];

const evidenceSchema = {
  type: "object",
  additionalProperties: false,
  properties: {
    id: { type: "string" },
    title: { type: "string" },
    source: { type: "string" },
    claim: { type: "string" },
  },
  required: ["id", "title", "source", "claim"],
};

const decisionSchema = {
  type: "object",
  additionalProperties: false,
  properties: {
    symbol: { type: "string" },
    action: { type: "string", enum: ["BUY", "SELL", "HOLD", "WATCH"] },
    target_weight: { type: "number" },
    confidence: { type: "number" },
    expected_return_20d: { type: "number" },
    expected_return_60d: { type: "number" },
    downside_20d: { type: "number" },
    upside_target: { type: "number" },
    downside_stop: { type: "number" },
    probability_up_20d: { type: "number" },
    probability_up_60d: { type: "number" },
    watch_direction: {type:"string",enum:["above","below"]},
    invalidation: {type:"string"},
    watch_trigger: { type: "number" },
    watch_expiry_days: { type: "number" },
    max_buy_price: { type: "number" },
    advisory_only: { type: "boolean" },
    buy_veto: { type: "boolean" },
    reason: { type: "string" },
    evidence_ids: { type: "array", items: { type: "string" } },
  },
  required: ["symbol", "action", "target_weight", "confidence", "reason", "evidence_ids"],
};

/** Every raw JSON Schema passed to workflow agent(). Keeping the schemas as
 * ordinary exported values lets startup/release checks run DSH's public
 * assertObjectJsonSchema() validator before a costly analysis round starts. */
export const WORKFLOW_AGENT_SCHEMAS = Object.freeze({
  baseResearch: {
    type: "object",
    additionalProperties: false,
    properties: {
      symbol: { type: "string" },
      role: { type: "string" },
      summary: { type: "string" },
      stance: { type: "string", enum: ["bullish", "bearish", "neutral", "unknown"] },
      confidence: { type: "number" },
      evidence: { type: "array", items: evidenceSchema },
      risks: { type: "array", items: { type: "string" } },
      data_quality: { type: "string" },
    },
    required: ["symbol", "role", "summary", "stance", "confidence", "evidence", "risks", "data_quality"],
  },
  debate: {
    type: "object",
    additionalProperties: false,
    properties: {
      symbol: { type: "string" },
      side: { type: "string" },
      thesis: { type: "string" },
      confidence: { type: "number" },
      evidence_ids: { type: "array", items: { type: "string" } },
      risks: { type: "array", items: { type: "string" } },
    },
    required: ["symbol", "side", "thesis", "confidence", "evidence_ids", "risks"],
  },
  researchManager: {
    type: "object",
    additionalProperties: false,
    properties: {
      symbol: { type: "string" },
      verdict: { type: "string" },
      confidence: { type: "number" },
      evidence_ids: { type: "array", items: { type: "string" } },
      open_risks: { type: "array", items: { type: "string" } },
    },
    required: ["symbol", "verdict", "confidence", "evidence_ids", "open_risks"],
  },
  trader: decisionSchema,
  portfolio: {
    type: "object",
    additionalProperties: false,
    properties: {
      summary: { type: "string" },
      cash_reserve_rationale: { type: "string" },
      decisions: { type: "array", items: decisionSchema },
    },
    required: ["summary", "cash_reserve_rationale", "decisions"],
  },
  riskView: {
    type: "object",
    additionalProperties: false,
    properties: {
      role: { type: "string" },
      assessment: { type: "string" },
      approved: { type: "boolean" },
      adjustments: { type: "array", items: { type: "string" } },
      evidence_ids: { type: "array", items: { type: "string" } },
    },
    required: ["role", "assessment", "approved", "adjustments", "evidence_ids"],
  },
  riskManager: {
    type: "object",
    additionalProperties: false,
    properties: {
      summary: { type: "string" },
      decisions: { type: "array", items: decisionSchema },
    },
    required: ["summary", "decisions"],
  },
  finalDecision: {
    type: "object",
    additionalProperties: false,
    properties: {
      summary: { type: "string" },
      decisions: { type: "array", items: decisionSchema },
      risks: { type: "array", items: { type: "string" } },
    },
    required: ["summary", "decisions", "risks"],
  },
});

// Fail during plugin composition, before an analysis run or any model call,
// using the exact public validator consumed by the workflow worker.
for (const schema of Object.values(WORKFLOW_AGENT_SCHEMAS)) {
  assertObjectJsonSchema(schema);
}

const BASE_RESEARCH_SCRIPT = `
const schema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.baseResearch)};
phase("基础研究");
const rows = await pipeline(args.symbols, async (_previous, symbol) => {
  const analyses = await parallel(args.roles.map((role) => async () => {
    const prompt = "你是" + args.role_instructions[role] + "。只研究 " + symbol + "（" + args.market.toUpperCase() + "）。必须先调用 investment_market_snapshot 和 investment_market_history；新闻/情绪角色必须先调用 investment_web_search（参数含 query/symbol/market，优先使用 research_plan 的 canonical queries）；只有该工具报错时才允许调用 web_search 回退，禁止直接调用 web_search。提交前必须按 coverage_checklist 自查财报日期、交付/出货、卖方评级三类各至少 2 条证据，合计至少 16 条；不足就补 canonical query。不得猜测数据。输出证据时每条给出稳定 id、标题、来源 URL 或投资工具名称、以及该证据支持的事实。结合授权书与以下有限历史记忆，但当前数据优先："
      + "输出要求（必须遵守）：先用 3–5 句给出结论，正文总长不超过 1200 个汉字（硬性预算，超预算视为不合格提交）；证据条目最多 12 条，每条一句话；只保留关键事实、反证、失效条件和数据缺口，不重复背景、不复述材料，不得为凑长度展开。"
      + "检索分三段，总次数不超过 20 次。第一段（最多 5 次，每类合并中英文关键词只查一次）：①业绩/公告：最近财报日期、下一次业绩日期、指引变化；②重大事件：近三个月回购/配售/监管/诉讼/召回/管理层变动；③经营数据：出货/交付/订单/产能/价格及行业同比；④卖方预期：至少两家机构的评级/目标价变动及日期；⑤资金与交易：南向净买卖、沽空比率、成交/量比异常。第二段（最多 10 次）：只针对第一段未确认的日期、数字或主源逐项定向补查，每次查询前先写明要补的缺口，优先港交所/公司公告/官方数据，同一事实最多两个来源。第三段（最多 5 次）：剩余不确定或反证自由检索；仍缺失的内容在 data_quality 明确写“未核实”。停止条件：五类问题各有至少一条可溯源证据，或达到 20 次；禁止为同一事实重复搜索。检索到 15 次时必须先评估缺口并停止扩展；达到 20 次必须立即停止检索并提交结构化结果，继续检索视为违反检索预算。"
      + JSON.stringify(args.memory).slice(0,3000);
    const options = {label:symbol + ":" + role,phase:"基础研究",schema};
    try { return await agent(prompt, options); }
    catch { return null; }
  }));
  return {symbol, analyses: analyses.filter(Boolean)};
});
return rows.filter(Boolean);
`;

const RESEARCH_DEBATE_SCRIPT = `
const debateSchema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.debate)};
const managerSchema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.researchManager)};
const traderSchema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.trader)};
phase("研究辩论与个股决策");
const rows = await pipeline(args.research, async (_previous, item) => {
  const source = JSON.stringify(item).slice(0,18000);
  const sides = [];
  for (let round = 1; round <= args.rounds; round += 1) {
    const prior = JSON.stringify(sides).slice(0,8000);
    const pair = await parallel([
      () => agent("你是多头研究员。第 " + round + " 轮针对 " + item.symbol + " 提出最强多头论证并回应既有观点；只能引用已有 evidence id，指出本方的数据缺口。基础材料：" + source + " 既有辩论：" + prior,{label:item.symbol+":bull-r"+round,phase:"研究辩论与个股决策",schema:debateSchema}),
      () => agent("你是空头研究员。第 " + round + " 轮针对 " + item.symbol + " 提出最强空头论证并回应既有观点；只能引用已有 evidence id，指出本方的数据缺口。基础材料：" + source + " 既有辩论：" + prior,{label:item.symbol+":bear-r"+round,phase:"研究辩论与个股决策",schema:debateSchema})
    ]);
    if (pair.length !== 2 || pair.some(row => !row)) throw new Error("多空意见不完整：" + item.symbol);
    sides.push(...pair);
  }
  const manager = await agent("你是研究经理。裁决 " + item.symbol + " 的多空辩论，检查证据是否真的支持结论，不得新增事实。基础研究与辩论：" + JSON.stringify({item,sides}).slice(0,22000),{label:item.symbol+":research-manager",phase:"研究辩论与个股决策",schema:managerSchema});
  if (!manager) return null;
  const trader = await agent("你是个股交易员。只研究 " + item.symbol + "。根据研究经理裁决和当前授权书给出 BUY/SELL/HOLD/WATCH 建议。买入须提供本股证据 ID、max_buy_price、upside_target 和 downside_stop；不设最低仓位。target_weight 是组合目标权重 0-1。缺关键证据或必要条件未满足不得买入，空仓用 WATCH，持仓单独复核。说明具体缺口，普通不确定性须评估影响。材料：" + JSON.stringify({entry:args.entries?.[item.symbol],manager,research:item.analyses,mandate:args.mandate,holding:args.holdings[item.symbol]||null}).slice(0,16000),{label:item.symbol+":trader",phase:"研究辩论与个股决策",schema:traderSchema});
  return trader ? {symbol:item.symbol,sides,manager,trader} : null;
});
return rows.filter(Boolean);
`;

const PORTFOLIO_SCRIPT = `
const schema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.portfolio)};
phase("组合草案");
const draft = await agent("你是组合构建经理。把逐只交易建议合并为相互一致的组合草案，遵守授权书的仓位、现金和换手边界；不能引用材料中不存在的 evidence id。现有账户、授权书、建议：" + JSON.stringify({holding_review:args.holdingReview,portfolio:args.portfolio,mandate:args.mandate,recommendations:args.recommendations}).slice(0,30000),{label:"portfolio-draft",phase:"组合草案",schema});
return draft;
`;

const RISK_SCRIPT = `
const viewSchema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.riskView)};
const managerSchema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.riskManager)};
phase("风险辩论");
const material = JSON.stringify({holding_review:args.holdingReview,draft:args.draft,portfolio:args.portfolio,mandate:args.mandate}).slice(0,30000);
const views = [];
for (let round = 1; round <= args.rounds; round += 1) {
  const prior = JSON.stringify(views).slice(0,8000);
  const trio = await parallel([
    () => agent("你是激进风险分析师。第 "+round+" 轮在不突破硬边界的前提下评估机会成本与仓位不足风险，并回应既有观点。材料："+material+" 既有观点："+prior,{label:"risk-aggressive-r"+round,phase:"风险辩论",schema:viewSchema}),
    () => agent("你是保守风险分析师。第 "+round+" 轮重点检查回撤、集中度、流动性、现金储备、数据缺口和极端情景，并回应既有观点。材料："+material+" 既有观点："+prior,{label:"risk-conservative-r"+round,phase:"风险辩论",schema:viewSchema}),
    () => agent("你是中立风险分析师。第 "+round+" 轮平衡收益风险，检查一致性和换手成本，并回应既有观点。材料："+material+" 既有观点："+prior,{label:"risk-neutral-r"+round,phase:"风险辩论",schema:viewSchema})
  ]);
  if (trio.length !== 3 || trio.some(row => !row)) throw new Error("风险三方意见不完整");
  views.push(...trio);
}
const manager = await agent("你是风险经理。裁决三方风险意见并给出修订后的决策清单；引擎稍后仍会独立执行不可绕过的硬风控。不得新增事实或证据。材料：" + JSON.stringify({material,views}).slice(0,32000),{label:"risk-manager",phase:"风险辩论",schema:managerSchema});
return {views,manager};
`;

const FINAL_SCRIPT = `
const schema = ${JSON.stringify(WORKFLOW_AGENT_SCHEMAS.finalDecision)};
phase("最终决策");
const result = await agent("你是最终投资组合经理。根据研究链路、组合草案和风险经理裁决给出最终清单。不得越过授权书，不得新增事实或 evidence id。依证据比较参与、等待与放弃。缺少关键依据、必要条件未达或风险未批准时不得买入，空仓用 WATCH。持仓独立复核。材料：" + JSON.stringify({holding_review:args.holdingReview,risk:args.risk,draft_votes:args.draftVotes,recommendations:args.recommendations,mandate:args.mandate}).slice(0,34000),{label:"portfolio-manager",phase:"最终决策",schema});
return result;
`;

const ROLE_INSTRUCTIONS = {
  technical_analyst: "技术分析师，负责价格趋势、动量、波动率、成交与关键价位",
  fundamentals_analyst: "基本面分析师，负责估值、财务质量、业务驱动与可验证的基本面事实",
  news_analyst: "新闻分析师，负责近期公司/行业/政策事件及时间敏感性",
  sentiment_analyst: "市场情绪分析师，负责资金、交易拥挤度、舆情与预期差",
};

function compact(value, depth = 0) {
  if (typeof value === "string") return value.length > 1600 ? value.slice(0, 1600) + "…" : value;
  if (value === null || typeof value !== "object") return value;
  if (depth > 7) return "[truncated]";
  if (Array.isArray(value)) return value.slice(0, 160).map((item) => compact(item, depth + 1));
  return Object.fromEntries(Object.entries(value).slice(0, 80).map(([key, item]) => [key, compact(item, depth + 1)]));
}

function uniqueSymbols(items) {
  const result = [];
  for (const item of items) {
    const symbol = String(item ?? "").trim();
    if (symbol && !result.includes(symbol)) result.push(symbol);
  }
  return result;
}

/** Stable idempotency id for one logical user request (same content -> same id). */
function stableCycleId(market, label, symbols) {
  const day = new Date().toISOString().slice(0, 10).replaceAll("-", "");
  let hash = 5381;
  for (const char of `${market}:${[...symbols].sort().join(",")}`) {
    hash = ((hash * 33) ^ char.codePointAt(0)) >>> 0;
  }
  return `${day}-${market}-${label}-${hash.toString(36).padStart(7, "0")}`.slice(0, 120);
}

/** Content fingerprint for the engine's short-TTL retry fallback only. */
function contentFingerprint(market, label, symbols) {
  let hash = 5381;
  for (const char of `${market}:${label}:${[...symbols].sort().join(",")}`) {
    hash = ((hash * 33) ^ char.codePointAt(0)) >>> 0;
  }
  return hash.toString(36).padStart(8, "0");
}

/**
 * Stable request identity from the DSH platform: the session id plus the
 * newest direct user message id. Retries inside the same user turn produce
 * the same identity; a NEW user message always produces a new one — even
 * when the content is identical. This is the primary cycle-id source; the
 * content hash is never used for it.
 */
function requestIdentity(exec) {
  const agent = exec?.agent;
  if (!agent || typeof agent !== "object") return null;
  const sessionId = String(agent.id ?? "").replace(/[^A-Za-z0-9_.-]+/g, "-").slice(0, 48);
  if (!sessionId) return null;
  const events = Array.isArray(agent.session?.events) ? agent.session.events : [];
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (
      event?.type === "user/message" &&
      event?.message?.source?.kind === "user" &&
      typeof event.message.id === "string" &&
      event.message.id
    ) {
      const messageId = String(event.message.id).replace(/[^A-Za-z0-9_.-]+/g, "-").slice(0, 40);
      if (messageId) return `${sessionId}-${messageId}`.slice(0, 120);
      break;
    }
  }
  return sessionId;
}

/** Normalize the symbols provenance: explicit targets are user-specified
 * unless the caller says they came from a screening pass. */
function resolveSymbolsSource(requested, symbols, autonomous) {
  const source = String(requested ?? "").trim().toLowerCase();
  if (source === "user" || source === "screening" || source === "autonomous") return source;
  if (symbols.length > 0) return "user";
  return autonomous ? "autonomous" : "screening";
}

function holdingMap(portfolio) {
  const result = {};
  for (const holding of Array.isArray(portfolio?.holdings) ? portfolio.holdings : []) {
    const symbol = String(holding?.code ?? holding?.symbol ?? "").trim();
    if (symbol) result[symbol] = holding;
  }
  return result;
}

function evidenceCount(value) {
  if (!value || typeof value !== "object") return 0;
  if (Array.isArray(value)) return value.reduce((total, item) => total + evidenceCount(item), 0);
  return (Array.isArray(value.evidence) ? value.evidence.length : 0) +
    Object.entries(value).filter(([key]) => key !== "evidence").reduce((total, [, item]) => total + evidenceCount(item), 0);
}

function validBaseResearch(rows, minimumAnalysts, minimumCitations, requireCitations, expectedSymbols = []) {
  const roles = Object.keys(ROLE_INSTRUCTIONS);
  const results = new Map((Array.isArray(rows) ? rows : []).map(row => [row?.symbol, row?.analyses]));
  const symbols = expectedSymbols.length ? expectedSymbols : uniqueSymbols([...results.keys()]);
  const coverage = symbols.map(symbol => {
    const byRole = new Map();
    const analyses = results.get(symbol);
    for (const result of Array.isArray(analyses) ? analyses : []) {
      if (result?.symbol !== symbol || !roles.includes(result.role) || byRole.has(result.role)) continue;
      if (typeof result.summary !== "string" || !result.summary.trim()) continue;
      if (requireCitations && (!Array.isArray(result.evidence) || result.evidence.length < minimumCitations)) continue;
      byRole.set(result.role, result);
    }
    const missing_roles = roles.filter(role => !byRole.has(role));
    return { symbol, missing_roles, confidence_multiplier: byRole.size ? 0.5 ** missing_roles.length : 0,
      analyses: [...byRole.values()] };
  });
  return {
    coverage,
    good: coverage.filter(row => row.analyses.length >= minimumAnalysts),
    failed: coverage.filter(row => row.analyses.length < minimumAnalysts).map(row => row.symbol),
  };
}

function pctValue(value, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return fallback;
  return number > 1 ? number / 100 : number;
}

// A split vote can open a smaller position only under a known mandate.
// Sizing is applied once, after voting, to a target weight (never an increment).
function probePolicy(mandate) {
  if (!["conservative","neutral","aggressive"].includes(mandate?.profile)) return null;
  const { three_vote_size_pct: share, max_position_pct: position, max_order_value_pct: order } = mandate;
  if (![share, position, order].every(n => Number.isFinite(n) && n > 0 && n <= 100) || share >= 100) return null;
  return { share, cap:Math.min(position, order) / 100 };
}

function voteInstructions(mandate) {
  const probe = probePolicy(mandate);
  return "对研究标的独立投票。BUY 填写正常目标权重和本股证据，程序统一计算仓位，请勿提前折算。" +
    (probe ? "四票买入按正常仓位，三票买入且风险经理同意时按受限预算的" + probe.share +
      "%试探。WATCH 或 HOLD 须填写 buy_veto。仅倾向观望且无硬性障碍填 false，缺关键数据、有待触发条件或明确反对买入填 true。任何否决都阻止买入。" :
      "买入需要四票一致。") + "持仓专项复核仍只允许 HOLD 或 SELL。";
}

export function reviewDecisions(final, research, recommendations, draft, risk, mandate, english = false, study = false) {
  const threshold = pctValue(mandate?.min_confidence, .60);
  const probe = probePolicy(mandate);
  const layers = [recommendations, draft?.decisions, risk?.manager?.decisions, final];
  return research.map(({symbol, analyses}) => {
    const chain = layers.map(rows => Array.isArray(rows) ? rows.filter(row => row?.symbol === symbol) : []);
    const rows = chain.map(group => group.length === 1 ? group[0] : null);
    const [trader, portfolio, manager, finalVote] = rows;
    const buys = rows.filter(row => row?.action === "BUY");
    const votes = buys.length;
    const consensus = {profile:mandate?.profile ?? null, votes,
      actions:{trader:trader?.action, draft:portfolio?.action, risk:manager?.action, final:finalVote?.action}};
    const evidence = new Set(analyses.flatMap(row => (row.evidence ?? []).filter(f => f?.claim && f?.source && f?.id).map(f => f.id)));
    const issues = [];
    if (analyses.length !== 4) issues.push("missing_coverage");
    if (chain.some(group => group.length !== 1)) issues.push("missing_or_duplicate_vote");
    if (!votes) issues.push("no_buy_votes");
    if (manager?.action !== "BUY") issues.push("risk_not_approved");
    if (votes < 3 || (votes === 3 && !probe)) issues.push("insufficient_votes");
    if (rows.some(r => r?.watch_trigger != null || r?.watch_expiry_days != null || r?.watch_direction != null ||
        r?.entry_status === "pending" || r?.prerequisite?.trim() ||
        (r?.action === "BUY" && r?.entry_status && r.entry_status !== "support"))) issues.push("pending_condition");
    if (rows.some(r => r?.buy_veto || r?.entry_status === "veto" || r?.action === "SELL")) issues.push("veto");
    if (rows.some(r => r?.advisory_only || r?.forced_deployment)) issues.push("non_executable");
    if (buys.some(r => !(r.confidence >= threshold && r.confidence <= 1))) issues.push("low_confidence");
    if (buys.some(r => !(r.target_weight > 0 && r.target_weight <= 1))) issues.push("invalid_weight");
    const studyIssues = study ? rows.flatMap(row => studyBallotIssues(row,evidence)) : [];
    issues.push(...studyIssues);
    consensus.blockers = [...new Set(issues)];
    consensus.first_blocker = consensus.blockers[0] ?? null;
    const watch = (reason, code = "invalid_ballot") => {
      if (!consensus.blockers.includes(code)) consensus.blockers.push(code);
      consensus.first_blocker ??= code;
      return {symbol, action:"WATCH", target_weight:0, confidence:0,
      evidence_ids:[], buy_consensus:consensus, reason: (english ? "Review withheld action. " : "复核后观望。") + reason};
    };
    const last = normalizedDecisions(chain[3], [symbol], [])[0];
    if (!finalVote || !last) return watch(english ? "Missing or duplicate final decision." : "最终决策缺失或重复。");
    // Never convert a sell or an unclassified/conditional observation into a purchase.
    const soft = row => ["WATCH","HOLD"].includes(row?.action) && row.buy_veto === false &&
      Number.isFinite(row.confidence) && row.confidence >= 0 && row.confidence <= 1 &&
      Number.isFinite(row.target_weight) && row.target_weight >= 0 && row.target_weight <= 1 &&
      row.watch_trigger == null && row.watch_expiry_days == null;
    const trial = votes === 3 && probe && manager?.action === "BUY" && rows.every(row => row?.action === "BUY" || soft(row));
    if (last.action !== "BUY" && !trial) {
      if (!consensus.blockers.length) {
        consensus.first_blocker = "invalid_ballot";
        consensus.blockers.push("invalid_ballot");
      }
      return {...last, buy_consensus:consensus};
    }
    if (studyIssues.length) return watch(english ? "Study ballot failed review." : "对照意见缺少条件、证据或完整价格计划。", studyIssues[0]);
    if (issues.includes("pending_condition")) return watch(english ? "Waiting for confirmation." : "必要条件尚未确认。","pending_condition");
    if (issues.includes("veto")) return watch(english ? "Explicit veto." : "存在否决意见。","veto");
    if (manager?.action !== "BUY") return watch(english ? "Risk manager did not approve this entry." : "风险经理未批准买入。","risk_not_approved");
    if (!trial && votes !== 4) {
      return watch(english ? "Insufficient votes, a veto or a pending condition." : "买入票数不足、存在否决或条件尚未满足。");
    }
    if (rows.some(row => row.buy_veto || row.advisory_only || row.forced_deployment) ||
        buys.some(row => !(Number.isFinite(row.confidence) && row.confidence >= threshold && row.confidence <= 1 &&
          Number.isFinite(row.target_weight) && row.target_weight > 0 && row.target_weight <= 1))) {
      return watch(english ? "Veto, advisory only, invalid weight or low confidence." : "有否决、仅供参考、仓位无效或买入置信度不足。");
    }
    // If the final manager abstains, anchor the plan to the risk manager's vote.
    const plan = last.action === "BUY" ? last : normalizedDecisions([manager], [symbol], [])[0];
    if (analyses.length !== 4 || buys.some(row => !row.evidence_ids?.length || row.evidence_ids.some(id => !evidence.has(id)))) {
      return watch(english ? "Unverified evidence for this symbol." : "缺少可追溯到本股四项研究的证据。","unverified_evidence");
    }
    // An explicit price plan belongs to a single hypothesis, never synthesize one across votes.
    if (buys.some(row => ["max_buy_price","downside_stop","upside_target"].some(key =>
        !Number.isFinite(row[key]) || row[key] <= 0))) {
      return watch(english ? "Incomplete entry or exit plan." : "买入方未给出完整的入场或退出计划。");
    }
    const ceiling = Math.min(...rows.map(row => row.max_buy_price).filter(v => v != null));
    const {downside_stop:stop, upside_target:target, plan_id} = buys[0];
    if (buys.some(row => row.downside_stop !== stop || row.upside_target !== target || row.plan_id !== plan_id)) {
      return watch(english ? "Different hypotheses cannot share votes." : "目标、失效位或方案编号不同，不能合票。","plan_mismatch");
    }
    // Unknown forecasts are omitted. Older reserve ballots used an unqualified zero for missing data.
    if (rows.some(row => row.expected_return_20d != null &&
        !(row.expected_return_20d === 0 && row.entry_status === "reserve" && soft(row) && !row.return_basis) &&
        !(Number.isFinite(row.expected_return_20d) && row.expected_return_20d > 0))) {
      return watch(english ? "Non-positive or invalid forecast." : "预期收益非正或无效。","nonpositive_forecast");
    }
    if (![ceiling, stop, target].every(Number.isFinite) || !(stop > 0 && stop < ceiling && target - ceiling >= 1.5 * (ceiling - stop))) {
      return watch(english ? "Invalid entry, exit or risk/reward." : "入场上限、止损、目标或风险收益不满足条件。","invalid_reward_risk");
    }
    const normal = Math.min(...buys.map(row => row.target_weight));
    const budget = trial ? Math.min(normal, probe.cap) : normal;
    const share = trial ? probe.share : 100;
    const weight = trial ? budget * share / 100 : budget;
    if (!(weight > 0)) return watch(english ? "No approved size." : "没有有效的获批仓位。");
    const label = trial ? (english ? "3/4 BUY, probe at " + share + "% of capped size. " : "3/4 票买入，按受限预算的 " + share + "% 试探。")
      : (english ? "4/4 BUY, normal sizing. " : "4/4 票买入，正常仓位。");
    return {...plan, ...(plan_id ? {plan_id} : {}), max_buy_price:ceiling, downside_stop:stop, upside_target:target,
      confidence:Math.min(...buys.map(row => row.confidence)), target_weight:weight,
      buy_consensus:{...consensus, blockers:[], first_blocker:null, normal_weight:normal, budget_weight:budget, size_pct:share},
      reason:(label + plan.reason).slice(0, 1000)};
  });
}

function normalizedDecisions(raw, allowedSymbols, forcedHolds) {
  const allowed = new Set(allowedSymbols);
  const forced = new Set(forcedHolds);
  const bySymbol = new Map();
  for (const item of Array.isArray(raw) ? raw : []) {
    const symbol = String(item?.symbol ?? "").trim();
    if (!allowed.has(symbol)) continue;
    let action = String(item?.action ?? "HOLD").toUpperCase();
    if (!["BUY", "SELL", "HOLD", "WATCH"].includes(action) || forced.has(symbol)) action = "HOLD";
    const watch = action === "WATCH";
    const weight = Number(item?.target_weight);
    const confidence = Number(item?.confidence);
    bySymbol.set(symbol, {
      symbol,
      action,
      target_weight: watch ? 0 : (Number.isFinite(weight) ? Math.max(0, Math.min(1, weight)) : 0),
      confidence: Number.isFinite(confidence) ? Math.max(0, Math.min(1, confidence)) : 0,
      ...(Number.isFinite(Number(item?.expected_return_20d)) ? { expected_return_20d: Number(item.expected_return_20d) } : {}),
      ...(Number.isFinite(Number(item?.expected_return_60d)) ? { expected_return_60d: Number(item.expected_return_60d) } : {}),
      ...(Number.isFinite(Number(item?.downside_20d)) ? { downside_20d: Number(item.downside_20d) } : {}),
      ...(Number.isFinite(Number(item?.upside_target)) ? { upside_target: Number(item.upside_target) } : {}),
      ...(Number.isFinite(Number(item?.downside_stop)) ? { downside_stop: Number(item.downside_stop) } : {}),
      ...(Number.isFinite(Number(item?.probability_up_20d)) ? { probability_up_20d: Number(item.probability_up_20d) } : {}),
      ...(Number.isFinite(Number(item?.probability_up_60d)) ? { probability_up_60d: Number(item.probability_up_60d) } : {}),
      ...(watch && Number.isFinite(item?.max_buy_price) && item.max_buy_price > 0 ? {max_buy_price:item.max_buy_price} : {}),
      ...(Number.isFinite(Number(item?.watch_trigger)) ? { watch_trigger: Number(item.watch_trigger) } : {}),
      ...(Number.isFinite(Number(item?.watch_expiry_days)) ? { watch_expiry_days: Number(item.watch_expiry_days) } : {}),
      ...Object.fromEntries(["watch_direction","invalidation","prerequisite","optional_review_price","buy_veto","entry_status","plan_id"]
        .filter(key => item[key] != null).map(key => [key, item[key]])),
      ...(item?.forced_deployment === true ? { forced_deployment: true } : {}),
      ...(item?.advisory_only === true ? { advisory_only: true } : {}),
      reason: forced.has(symbol) ? message("research.incomplete") : String(item?.reason ?? "") .slice(0, 1000),
      evidence_ids: uniqueSymbols(Array.isArray(item?.evidence_ids) ? item.evidence_ids : []).slice(0, 30),
    });
  }
  for (const symbol of forced) {
    if (allowed.has(symbol) && !bySymbol.has(symbol)) bySymbol.set(symbol, {symbol,action:"HOLD",target_weight:0,confidence:0,reason:message("research.incomplete"),evidence_ids:[]});
  }
  return [...bySymbol.values()];
}

class AnalysisCancelled extends Error {
  constructor(analysis) {
    super(message("workflow.analysis.stopped"));
    this.analysis = analysis;
  }
}

function checkCancellation(payload) {
  if (payload?.analysis?.status === "cancelled") throw new AnalysisCancelled(payload.analysis);
}

async function submitReadyRun(client, run, label, note) {
  const cycleId = run.cycle_id;
  const current = (await client.get("/api/config"))?.config;
  if (current && (current.autonomous?.enabled !== true || current.autonomous?.auto_execute !== true || current.autonomous?.operation_mode === "manual" || current.schedule?.auto_rounds_enabled === false || (run.catch_up && current.autonomous?.trade_on_catch_up !== true))) {
    return {run, execution:{status:"not_submitted", reason_code:"AUTO_EXECUTION_DISABLED"}};
  }
  const decisions = run.decisions ?? [];
  const execution = await client.issue("submit_decisions", {market:run.market,decisions,label,note,idempotency_key:cycleId}, {requestedBy:"dsh-analysis-workflow",timeoutMs:300000});
  const complete = await saveRunState(client, "/api/analysis/runs/complete", {cycle_id:cycleId,decisions,execution:compact(execution),report:execution?.report??null,audit_file:execution?.audit_file??null,warnings:run.warnings??[]});
  return {run:complete.analysis ?? run, execution:compact(execution)};
}

function stageLabels(stage, args) {
  if (stage === "base_research") return args.symbols.flatMap(symbol => args.roles.map(role => symbol + ":" + role));
  if (stage === "research_debate") return args.research.flatMap(item => [
    ...Array.from({ length: args.rounds }, (_, index) => [item.symbol + ":bull-r" + (index + 1), item.symbol + ":bear-r" + (index + 1)]).flat(),
    item.symbol + ":research-manager", item.symbol + ":trader",
  ]);
  if (stage === "portfolio_draft") return ["portfolio-draft"];
  if (stage === "risk_review") return [...Array.from({ length: args.rounds }, (_, index) => ["aggressive", "conservative", "neutral"].map(role => "risk-" + role + "-r" + (index + 1))).flat(), "risk-manager"];
  return ["portfolio-manager"];
}

function completeDebateRow(row, rounds) {
  return Boolean(row?.symbol && row.manager && row.trader && Array.isArray(row.sides) &&
    row.sides.length === 2 * rounds && row.sides.every(Boolean));
}

function requireCompleteStage(stage, value, args, failure, partial = false) {
  if (failure) throw new Error(failure);
  let complete = true;
  if (stage === "research_debate") {
    const symbols = new Set((args.research ?? []).map(row => row.symbol));
    complete = Array.isArray(value) && (value.length === symbols.size || (partial && value.length > 0)) &&
      value.every(row => completeDebateRow(row, args.rounds) && symbols.delete(row.symbol));
  } else if (stage === "portfolio_draft" || stage === "final_decision") {
    complete = value && Array.isArray(value.decisions);
  } else if (stage === "risk_review") {
    complete = Array.isArray(value?.views) && value.views.length === 3 * args.rounds &&
      value.views.every(Boolean) && value.manager && Array.isArray(value.manager.decisions);
  }
  if (!complete) throw new Error(failure ?? (message("workflow.required.stage.roles.returned.incomplete.results") + stage));
}

async function runStageAgents(ctx, client, exec, activeRuns, cycleId, stage, script, args, maxAgents, policyRun, thinking, balanceError) {
  exec.signal?.throwIfAborted();
  const controller = new AbortController();
  const signal = exec.signal ? AbortSignal.any([exec.signal, controller.signal]) : controller.signal;
  const scope = policyRun?.policy.begin(exec.agent, policyRun.gateway, stage, stageLabels(stage, args), signal,
    stage === "base_research" ? 12 : Math.min(32, 10 + Math.ceil(policyRun.symbols.length / 4)), policyRun.registry);
  const thinkingScope = thinking?.begin(exec.agent, stage, stageLabels(stage, args), signal);
  let run;
  try {
    run = ctx.workflowEngine.start({
      script,
      meta:{name:"investment-" + stage.replaceAll("_", "-"),description:"AI Trading Automation fixed " + stage + " stage",phases:[{title:stage}]},
      // Optional fields may be undefined in internal JS objects. The PTC
      // process channel admits JSON only; omit those fields before crossing it.
      args: JSON.parse(JSON.stringify(args)),
      parent:exec.agent,
      signal,
      maxTotalAgents:Math.max(1, maxAgents),
    });
  } catch (error) { scope?.close(); thinkingScope?.close(); throw error; }
  activeRuns.set(String(run.id), {cycleId,stage,scope,thinkingScope});
  // Stop both pending and running child agents through DSH's abort fanout.
  let polling = false;
  const timer = setInterval(async () => {
    const failure = balanceError();
    if (failure) { controller.abort(new Error(failure)); return; }
    if (polling) return;
    polling = true;
    try {
      const payload = await client.get("/api/analysis/run?cycle_id="+encodeURIComponent(cycleId), {timeoutMs:3000});
      if (payload?.analysis?.status === "cancelled") controller.abort(new AnalysisCancelled(payload.analysis));
    } catch { /* transient API failures do not cancel healthy research */ }
    finally { polling = false; }
  }, 1000);
  try {
    const settled = await run.result;
    signal.throwIfAborted();
    return settled;
  } finally {
    clearInterval(timer);
    activeRuns.delete(String(run.id));
    scope?.close();
    thinkingScope?.close();
    controller.abort();
    try { await run.dispose(); }
    catch (error) { console.warn("Workflow cleanup failed:", String(error?.message ?? error)); }
  }
}

async function executeStage(ctx, client, exec, activeRuns, cycleId, stage, script, args, maxAgents, policyRun, briefRun, thinking, meter, beforeCheckpoint, capture) {
  checkCancellation(await saveRunState(client, "/api/analysis/runs/update", {cycle_id:cycleId,stage,event:"stage_start"}));
  // The SDK returns null for refusal, truncation or missing structured output.
  if (stage !== "base_research") script = `
const requiredAgent = async (prompt, options) => {
  const result = await agent(prompt, options);
  if (result == null) throw new Error((args.output_language === "en" ? "Required role did not return complete structured output: " : "必要角色未返回完整结构化结果：") + options.label);
  return result;
};
` + script.replace(/\bagent\(/g, "requiredAgent(");
  // The frozen output language never changes identifiers or source quotations.
  const phaseCodes = {"基础研究":"base_research","研究辩论与个股决策":"research_debate","组合草案":"portfolio_draft","风险辩论":"risk_review","最终决策":"final_decision"};
  for (const [title, code] of Object.entries(phaseCodes)) script = script.replaceAll(JSON.stringify(title), JSON.stringify(code));
  script = script.replace(/\bagent\(/g, "languageAgent(");
  script = `
const roleInstruction = label => {
  const role = label.split(":").pop().replace(/-r[0-9]+$/, "");
  const task = args.roleStudy?.[role];
  if (args.roleStudy && !task && !args.allowUnmappedRole) throw new Error("Unknown research role: " + role);
  return [task, args.evidenceInstructions?.[role]].filter(Boolean).map(t=>"\\n"+t).join("");
};
const dispatchRole = ${args.strategyRoster
  ? `(prompt, options) => (${strategyAgent.toString()})(agent, prompt, options, args.strategyRoster)`
  : "(prompt, options) => agent(prompt, options)"};
const languageAgent = (prompt, options) => dispatchRole(prompt + roleInstruction(options.label) + (args.voteInstructions && (options.label.endsWith(":trader") || ["portfolio-draft","risk-manager","portfolio-manager"].includes(options.label)) ? "\\n" + args.voteInstructions : "") + (args.holdingReview ? "\\n" + args.holdingReview.instructions : "") + "\\n\\nOUTPUT LANGUAGE CONTRACT: " + (args.output_language === "en" ? "Write all generated prose fields (summary, claim, thesis, rebuttal, rationale, assessment, reason, risks, data_quality and explanations) in English. Use the same research, evidence and risk constraints. English prose budget: at most 700 words per base role (other role budgets remain unchanged)." : "使用简体中文填写所有新生成的自然语言字段。") + " Preserve JSON keys, tickers, actions, currencies, numerical values, evidence IDs, tool names and verbatim source quotes exactly. Never translate source titles or fabricate company names. This output-language rule takes precedence over prose-language examples in the role instructions.", options);
` + script;

  if (process.env.ATA_SERVER_MODE === "1") {
    args.roleLimit = roleLimit();
    script = boundedScript(script);
    stageSample(stage,args.symbols?.length ?? args.research?.length ?? args.recommendations?.length ?? 0,args.roleLimit);
  }
  const balanceError = () => meter.hasInsufficientBalance?.(cycleId, stage)
    ? args.output_language === "en"
      ? "The model API balance is insufficient. Completed stages are saved and can be resumed when the balance is available."
      : "模型 API 余额不足。已保存完成的阶段，余额恢复后可以续跑。"
    : undefined;
  const execute = async (inputs, agentLimit) => {
    if (balanceError()) throw new Error(balanceError());
    const result = await runStageAgents(ctx, client, exec, activeRuns, cycleId, stage, script, inputs, agentLimit, policyRun, thinking, balanceError);
    if (balanceError()) throw new Error(balanceError());
    if (capture && result.stopReason !== "completed" && /Required role did not return|必要角色未返回/.test(String(result.error?.message ?? result.error))) {
      return {...result,value:[]};
    }
    if (result.stopReason !== "completed") throw new Error(balanceError() ?? result.error ?? ("workflow stage " + stage + " " + result.stopReason));
    return result;
  };

  const partial = !briefRun && !policyRun?.strict;
  const key = stage === "base_research" ? "symbols" : stage === "research_debate" ? "research" : null;
  // Bound peak parallelism on the small cloud instance. Portfolio and risk
  // stages still receive a single combined universe.
  const batchSize = 1;
  const batched = key && partial && process.env.ATA_SERVER_MODE === "1" && args[key].length > batchSize;
  const settled = batched ? {value:[], agentsStarted:0} : await execute(args, maxAgents);
  if (batched) {
    for (let i = 0; i < args[key].length; i += batchSize) {
      const batch = args[key].slice(i, i + batchSize);
      const inputs = {...args, [key]:batch};
      if (inputs.packets) inputs.packets = Object.fromEntries(batch.map(symbol => [symbol, args.packets[symbol]]));
      const result = await execute(inputs, Math.ceil(maxAgents * batch.length / args[key].length));
      if (!Array.isArray(result.value)) throw new Error("Invalid research batch: " + stage);
      settled.value.push(...result.value);
      settled.agentsStarted += result.agentsStarted ?? 0;
    }
  }
  let agentsStarted = settled.agentsStarted;
  let value = settled.value;
  if (stage === "research_debate" && partial && Array.isArray(value)) {
    value = value.filter(row => completeDebateRow(row, args.rounds) && row.trader.symbol === row.symbol);
  }
  // A failed parallel mapper produces a missing row. Repair only that stock
  // once, and reuse all the other complete debates from this attempt.
  if (stage === "research_debate" && !briefRun && !balanceError() && Array.isArray(value) &&
      value.length > 0 && value.length === args.research.length - 1 && value.every(row => completeDebateRow(row, args.rounds))) {
    const completed = new Map(value.map(row => [row.symbol, row]));
    const missing = args.research.filter(item => !completed.has(item.symbol));
    if (missing.length === 1) {
      checkCancellation(await client.get("/api/analysis/run?cycle_id=" + encodeURIComponent(cycleId)));
      const note = args.output_language === "en" ? "Retrying the incomplete debate for " : "补跑辩论结果缺失的标的 ";
      await client.post("/api/analysis/runs/events", {
        cycle_id: cycleId, stage, event: "log", message: note + missing[0].symbol,
      }).catch(() => {});
      const retryArgs = { ...args, research: missing };
      const retry = await execute(retryArgs, 2 * args.rounds + 2);
      if (!partial || (retry.value?.length && completeDebateRow(retry.value[0], args.rounds))) {
        requireCompleteStage(stage, retry.value, retryArgs, balanceError());
        completed.set(missing[0].symbol, retry.value[0]);
        value = args.research.map(item => completed.get(item.symbol));
      }
      agentsStarted = (agentsStarted ?? 0) + (retry.agentsStarted ?? 0);
    }
  }
  if (briefRun) {
    if (value?.format !== BRIEF_FORMAT || value.stage !== stage || !Array.isArray(value.briefs)) throw new Error(message("workflow.brief.stage.contract.mismatch"));
    briefRun.bundle.stages[stage] = value.briefs;
    briefRun.bundle.errors ??= {};
    briefRun.bundle.errors[stage] = value.errors ?? [];
    value = value.data;
    if (stage === "base_research") {
      const facts = new Map();
      for (const row of value ?? []) for (const analysis of row.analyses ?? []) for (const fact of analysis.evidence ?? []) {
        const previous = facts.get(fact.id);
        if (previous && JSON.stringify(previous) !== JSON.stringify(fact)) throw new Error(message("workflow.conflicting.evidence.id.in.briefs") + fact.id);
        facts.set(fact.id, fact);
      }
      briefRun.bundle.facts = [...facts.values()];
    }
    // The report/resume depends on these full arguments. Unlike auxiliary
    // archives, a missing brief archive must stop this experimental path.
    if (stage !== "base_research" && briefRun.bundle.errors[stage].length) throw new Error(message("workflow.brief.binding.failed") + briefRun.bundle.errors[stage].map(row => row.label + " " + row.error).join("；"));
  }
  // Archive the raw value immediately. Later stages and durable checkpoints
  // retain the compact form, but failure/resume cannot discard this evidence.
  if (capture) {
    capture.agents += agentsStarted ?? 0;
    return Array.isArray(value) ? value : [];
  }
  requireCompleteStage(stage, value, args, balanceError(), partial);
  beforeCheckpoint?.(value);
  policyRun?.validate(stage, value, args);
  if (policyRun) policyRun.gateway.stageResults[stage] = structuredClone(value);
  const result = compact(value);
  exec.signal?.throwIfAborted();
  checkCancellation(await saveCheckpoint(client, {cycle_id:cycleId,stage,result,archives:{[stage]:value,...(briefRun ? {research_briefs:briefRun.bundle} : {})},agents_started:agentsStarted,evidence_count:evidenceCount(result),
    ...(briefRun ? { research_format: BRIEF_FORMAT } : {}),
    ...(thinking ? { research_thinking: THINKING_POLICY } : {}),
    ...(policyRun ? { evidence_registry: policyRun.registry(), tool_policy: policyRun.gateway.summary() } : {})}));
  return briefRun ? value : result;
}

/** Register the deterministic multi-stage analysis tool. */
export function registerAnalysisWorkflow(ctx, client, registerTool, { cacheOptimization = false, sharedResearch = false, researchPolicy = "off", lightweightResults = false, uniformOutput = false, strictEvidence = true, researchRoles = false, deduplicateResearch = false, researchBriefs = false, selectiveFastThinking = false, singleConversationBaseResearch = false } = {}) {
  if (!["off", "observe", "enforce"].includes(researchPolicy)) throw new Error("researchPolicy must be off, observe or enforce");
  if (researchBriefs && (researchRoles || deduplicateResearch || uniformOutput || researchPolicy !== "off")) throw new Error(message("workflow.the.researchbriefs.experiment.requires.other.role.deduplication.output.and.tool."));
  if (researchBriefs) assertObjectJsonSchema(briefSchema(WORKFLOW_AGENT_SCHEMAS.baseResearch));
  if (selectiveFastThinking && (researchBriefs || researchRoles || deduplicateResearch || uniformOutput || researchPolicy !== "off")) throw new Error(message("workflow.the.selectivefastthinking.experiment.requires.other.role.deduplication.output.an"));
  const thinking = selectiveFastThinking ? installResearchThinking(ctx) : null;
  const policy = researchPolicy !== "off" || researchRoles || deduplicateResearch ? installResearchPolicy(ctx, { schemas: WORKFLOW_AGENT_SCHEMAS, strictEvidence, uniformOutput, researchRoles }) : null;
  const collectShared = sharedResearch || cacheOptimization || Boolean(policy) || researchBriefs;
  const baselineScripts = researchBriefs ? briefWorkflowScripts(WORKFLOW_AGENT_SCHEMAS) : collectShared ? cacheWorkflowScripts(WORKFLOW_AGENT_SCHEMAS, { researchRoles, singleBase: singleConversationBaseResearch }) : null;
  const summarize = lightweightResults ? analysisSummary : value => value;
  const activeRuns = new Map();
  installCoordinatorGuard(ctx);
  const meter = ctx.get?.("analysisMeter") ?? installAnalysisMeter(ctx, client);
  if (typeof ctx.on === "function") {
    // The DSH workflow engine publishes BOTH arguments:
    //   workflow/agent-start (info, agent)   info={id,meta}  agent={seq,label,phase?,childId}
    //   workflow/agent-end   (info, agent)   agent gains outcome: completed|failed|cancelled
    // Historically only `info.id` was used, so the engine could count subagents
    // but never say WHICH one ran, in which phase, for how long, or why it
    // failed. Forwarding the published identity is what makes the analysis
    // timeline real. These events go to /runs/events (timeline semantics), not
    // /runs/update (checkpoint semantics).
    ctx.on("workflow/agent-start", (info, agent) => {
      const active = activeRuns.get(String(info.id));
      if (!active) return;
      active.scope?.bind(agent?.childId, agent?.label);
      active.thinkingScope?.bind(agent?.childId, agent?.label);
      meter.bind(active.cycleId, active.stage, agent?.childId, agent?.label);
      void client.post("/api/analysis/runs/events", {
        cycle_id:active.cycleId,
        stage:active.stage,
        event:"agent_start",
        seq:agent?.seq,
        label:agent?.label,
        phase:agent?.phase,
        child_id:agent?.childId,
      }).catch(() => {});
    });
    ctx.on("workflow/agent-end", (info, agent) => {
      const active = activeRuns.get(String(info.id));
      if (!active) return;
      void client.post("/api/analysis/runs/events", {
        cycle_id:active.cycleId,
        stage:active.stage,
        event:"agent_end",
        seq:agent?.seq,
        label:agent?.label,
        phase:agent?.phase,
        child_id:agent?.childId,
        outcome:agent?.outcome,
      }).catch(() => {});
    });
    // Phase boundaries and workflow logs enrich the timeline without needing
    // any engine schema change.
    ctx.on("workflow/phase", (info, title) => {
      const active = activeRuns.get(String(info.id));
      if (!active || !title) return;
      void client.post("/api/analysis/runs/events", {
        cycle_id:active.cycleId, stage:active.stage, event:"log",
        level:"info", message:message("workflow.stage.advanced") + String(title).slice(0,200),
      }).catch(() => {});
    });
  }

  registerTool(
    ctx,
    "investment_analysis_workflow",
    "AI Trading Automation 固定的多角色投资分析流程入口，是唯一可信的完整/深度分析实现。用户点名证券时把 symbols 传入（symbols_source=user），只分析这些标的、绝不混入选股池；用户要求先选股时，先用选股工具得到标准化列表，再把结果以 symbols_source=screening 传入。手动对话中本工具是启动器：返回 cycle_id 后立即用 investment_analysis_status 轮询进度，不要重复调用本工具，也不要自己用行情/新闻工具重写分析。流程固定为：四类基础研究→多空辩论→研究经理→个股交易员→组合草案→三方风险辩论→风险经理→最终组合经理，各阶段持久化并可续跑；分析只生成方案，成交必须等用户批准后用 investment_submit_decisions（带同一 idempotency_key）提交。",
    {
      market:{type:"string",required:true,description:"市场代码：cn、hk、us 或 etf",default:"cn"},
      symbols:{type:"array",description:"目标证券代码列表；用户点名或选股结果。留空则只允许在自主调度轮次中由流程内部选股",items:{type:"string"}},
      symbols_source:{type:"string",description:"symbols 的来源：user（用户指定）或 screening（选股结果）；留空自动推断"},
      submit:{type:"boolean",description:"是否提交最终决策；手动会话必须为 false",default:false},
      label:{type:"string",description:"轮次标签"},
      cycle_id:{type:"string",description:"可选稳定幂等键；同一键只启动一个轮次，超时重试不会重复启动"},
      retry:{type:"boolean",description:"用户明确要求恢复失败轮次时才设为 true；普通启动、轮询或自动修复不得开启",default:false},
    },
    singleRoundAttempt(async ({market,symbols:requestedSymbols,symbols_source:requestedSource,submit=false,label="analysis",cycle_id:requestedCycleId,retry=false}, exec) => {
      const normalizedMarket = String(market ?? "").trim().toLowerCase();
      if (!MARKETS.has(normalizedMarket)) throw new Error(message("workflow.market.must.be.cn.hk.us.or.etf"));
      const autonomous = process.env.ATA_AUTONOMOUS_ROUND === "1";
      if (process.env.ATA_READONLY_STUDY) {
        if (!process.env.INVESTMENT_CYCLE_ID || normalizedMarket !== "us") throw new Error("Missing study binding");
        submit = false;
        requestedCycleId = process.env.INVESTMENT_CYCLE_ID;
      }
      if (submit && !autonomous) throw new Error(message("workflow.a.manual.conversation.cannot.submit.directly.present.the.plan.and.obtain.user.ap"));
      const symbols = uniqueSymbols(Array.isArray(requestedSymbols) ? requestedSymbols : []);
      const symbolsSource = resolveSymbolsSource(requestedSource, symbols, autonomous);
      const safeLabel = String(label || "analysis").replace(/[^A-Za-z0-9_.-]+/g,"-").slice(0,40) || "analysis";

      // ── two-block boundary, enforced in code: the MANUAL entry requires an
      // explicit standardized symbol list (user-named or screening-derived).
      // Only autonomous scheduling may fall back to internal screening. ──
      if (!autonomous && symbols.length === 0) {
        throw new Error(message("workflow.manual.analysis.requires.explicit.securities.screen.first.with.investment.run.sc"));
      }

      // ── cycle id: platform request identity is the PRIMARY source; the
      // engine-injected id covers headless rounds; a random id covers the
      // rare executor without session context. ──
      const identity = requestIdentity(exec);
      const cycleId = String(
        requestedCycleId ||
        process.env.INVESTMENT_CYCLE_ID ||
        (identity ? "req-" + identity : "auto-" + String(typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : Date.now()).replace(/[^A-Za-z0-9_.-]+/g, "-"))
      ).replace(/[^A-Za-z0-9_.-]+/g,"-").slice(0,120);

      if (!autonomous) {
        // Web/manual session: launch the durable engine round and return
        // immediately. The heavy pipeline runs in the engine's headless
        // worker — the SAME fixed workflow implementation the scheduler
        // uses — so no browser or tool HTTP request has to stay open for
        // the analysis duration, and a retry with the same cycle_id never
        // starts a second round.
        const started = await client.post("/api/analysis/rounds/start", {
          cycle_id: cycleId,
          market: normalizedMarket,
          symbols,
          symbols_source: symbolsSource,
          label: safeLabel,
          retry: Boolean(retry),
          // Only used by the engine's short-TTL retry fallback when the
          // launcher lacked session context (identity-less ids).
          dedupe_fingerprint: identity ? undefined : contentFingerprint(normalizedMarket, safeLabel, symbols),
        }, { timeoutMs: 60000 });
        const run = started?.analysis ?? {};
        return {
          mode: "async",
          cycle_id: cycleId,
          started: Boolean(started?.started),
          duplicate: Boolean(started?.duplicate),
          status: run.status ?? "running",
          current_stage: run.current_stage ?? "preparing",
          symbols: run.symbols ?? symbols,
          symbols_source: run.symbols_source ?? symbolsSource,
          hint: run?.status === "failed" ? message("workflow.this.round.failed.and.was.not.restarted.report.the.original.error.resume.with.th") : run?.status === "cancelled" ? message("workflow.this.round.was.stopped.its.original.cycle.id.will.not.restart") : message("workflow.check.progress.with.investment.analysis.status.cycle.id") + cycleId + message("workflow.do.not.restart.or.reimplement.the.analysis"),
        };
      }

      if (!exec?.agent) throw new Error(message("workflow.a.valid.dsh.session.is.required.for.the.full.analysis.workflow"));
      const deadline = Number(process.env.ATA_ROUND_DEADLINE_MS);
      if (Number.isFinite(deadline) && deadline > 0) {
        if (deadline <= Date.now()) throw new Error(message("workflow.the.background.round.timed.out.checkpoints.are.retained.restarting.research.is.p"));
        const remaining = Math.max(1, deadline - Date.now());
        exec = {...exec, signal: exec.signal ? AbortSignal.any([exec.signal, AbortSignal.timeout(remaining)]) : AbortSignal.timeout(remaining)};
        exec.signal.throwIfAborted();
      }
      let started = false;
      let gateway;
      const warnings = [];
      try {
        stageSample("startup",0,0);
        const [status, account, mandatePayload, configPayload, previousPayload] = await Promise.all([
          client.get("/api/status"),
          client.get("/api/portfolio/"+normalizedMarket),
          client.get("/api/mandate"),
          client.get("/api/config"),
          client.get("/api/analysis/runs?market="+normalizedMarket+"&limit=3").catch(() => ({runs:[]})),
        ]);
        if (status?.control?.kill_switch || status?.control?.kill_switch_active) throw new Error(message("workflow.the.engine.is.paused.or.emergency.stopped.no.analysis.round.was.started"));
        let portfolio=account;
        const holdings = holdingMap(portfolio);
        const holdingSymbols = Object.keys(holdings);
        const config = configPayload?.config ?? {};
        const workflowConfig = config?.autonomous?.agent_workflow ?? {};
        const maxUniverse = 8;

        // ── target universe: explicit symbols win; screening is the fallback ──
        let targets = uniqueSymbols(symbols);
        let screeningNote = null;
        let screeningAudit = null;
        let holdingsOnly = false;
        if (targets.length === 0) {
          const admission = await saveRunState(client, "/api/analysis/runs/start", {cycle_id:cycleId,market:normalizedMarket,label:safeLabel,symbols:[],symbols_source:"screening",submit:Boolean(submit)});
          started = true;
          if (["completed","cancelled","failed","ready_for_execution"].includes(admission.analysis?.status)) return {...summarize(admission.analysis),done:true};
          await saveRunState(client, "/api/analysis/runs/update", {cycle_id:cycleId,stage:"screening",event:"stage_start"});
          // Reuse the cached screening only while it is fresh (30 minutes);
          // otherwise re-screen so an autonomous round never runs on a stale pool.
          const SCREENING_TTL_MS = Number(config?.screening?.refresh_minutes ?? 30) * 60 * 1000;
          const savedScreen = admission.analysis?.checkpoints?.screening?.result;
          let screeningPayload = savedScreen ? {cached:true, screening:savedScreen} : await client.get("/api/screening/"+normalizedMarket);
          const cachedScreening = screeningPayload?.screening;
          const cachedAt = Date.parse(String(cachedScreening?.generated_at ?? cachedScreening?.audited_at ?? ""));
          stageSample("screening",0,0);
          const forceRefresh = admission.analysis?.scheduled_slot && normalizedMarket === "us" && process.env.ATA_SERVER_MODE === "1";
          const screeningFresh = !forceRefresh && Boolean(screeningPayload?.cached && cachedScreening?.research_symbols && Number.isFinite(cachedAt) && (Date.now() - cachedAt) <= SCREENING_TTL_MS);
          if (!savedScreen && !screeningFresh) {
            const six = admission.analysis?.research_policy?.entry_policy===SIX_US;
            screeningPayload = await client.issue("run_screening", {market:normalizedMarket,...(six?{strategy_cycle:cycleId}:{})}, {requestedBy:"dsh-analysis-workflow",timeoutMs:300000});
          }
          const screening = screeningPayload?.screening ?? screeningPayload;
          const selected = uniqueSymbols(screening?.research_symbols ?? screening?.audit?.research_symbols ?? []);
          screeningNote = message("workflow.targets.came.from.screening.and.holdings.screened.within.the.automatic.round");
          targets = selected;
          screeningAudit = screening?.audit ?? screening;
          const frozenPolicy=admission.analysis?.research_policy;
          if (!savedScreen && frozenPolicy?.plan_version===OPPORTUNITY_VERSION &&
              admission.analysis?.research_study===STUDY && !submit && !admission.analysis.submit &&
              !screeningAudit.quote_health?.blocked) {
            const due=(frozenPolicy.rechecks??[]).filter(x=>!holdings[x.symbol]).slice(0,1);
            if (due.length) {
              targets=uniqueSymbols([...due.map(x=>x.symbol),...selected]).slice(0,Math.max(1,selected.length));
              screeningAudit={...screeningAudit,research_symbols:targets,opportunity_rechecks:due};
            }
          }
          holdingsOnly = !targets.length && admission.analysis?.scheduled_slot && normalizedMarket === "us" &&
            screeningAudit?.selection_version === 4 && holdingContext(holdings, [], screeningAudit).length > 0;
          await saveRunState(client, "/api/analysis/runs/update", {cycle_id:cycleId,stage:"screening",event:"checkpoint",result:screeningAudit});
        } else {
          screeningNote = message("workflow.targets.were.explicitly.selected.by.the.caller") + symbolsSource + message("workflow.screening.pool.securities.were.not.added");
        }
        if (!holdingsOnly && !targets.length && (screeningAudit?.scored_count > 0 || screeningAudit?.quote_health?.blocked)) {
          const note = screeningAudit?.quote_health?.blocked ? "行情覆盖不足，暂停新开仓 / Insufficient verified quotes." : process.env.ATA_OUTPUT_LANGUAGE === "en" ? "No candidate met the quality floor. No orders." : "本轮已评分，无标的达到研究门槛，保持原仓位。";
          const saved = await saveRunState(client, "/api/analysis/runs/complete", {
            cycle_id:cycleId, decisions:[], warnings:[note], execution:{status:"no_candidates", fills:[]},
          });
          return {...summarize(saved.analysis),done:true,screening_note:note};
        }
        if (!holdingsOnly && targets.length === 0) throw new Error(message("workflow.screening.and.holdings.are.empty.analysis.cannot.start"));
        if (targets.length > maxUniverse) throw new Error("每轮最多研究8只标的 / At most 8 securities per research round");

        const researchRounds = Math.max(1,Math.min(3,Number(workflowConfig.research_debate_rounds ?? 1)));
        const riskRounds = Math.max(1,Math.min(3,Number(workflowConfig.risk_debate_rounds ?? 1)));
        const expectedAgents = targets.length * (6 + 2 * researchRounds) + 3 * riskRounds + 3;
        const startPayload = await saveRunState(client, "/api/analysis/runs/start", {cycle_id:cycleId,market:normalizedMarket, ...(["zh","en"].includes(process.env.ATA_OUTPUT_LANGUAGE) ? {output_language:process.env.ATA_OUTPUT_LANGUAGE} : {}),label:safeLabel,symbols:targets,symbols_source:symbolsSource,submit:Boolean(submit),catch_up:process.env.ATA_ROUND_CATCH_UP === "1",holding_symbols:holdingSymbols,expected_agents:expectedAgents,...(screeningAudit ? {screening:{audit:screeningAudit}} : {})});
        started = true;
        meter.begin(cycleId, exec.agent);
        const runState = startPayload.analysis ?? {};
        setInvocationLanguage(runState.output_language ?? "zh");
        if (["completed", "cancelled", "failed"].includes(runState.status)) return {...summarize(runState),resumed:true,done:true};
        if (runState.status === "ready_for_execution") {
          if (!submit || !runState.submit) return {...summarize(runState),resumed:true,done:true};
          const saved = await submitReadyRun(client, runState, safeLabel, message("workflow.submit.the.saved.final.decisions.for.this.paper.round"));
          return {...summarize(saved.run),execution:saved.execution,resumed:true,done:true};
        }
        const checkpoints = runState.checkpoints ?? {};
        const mandate = runState.round_mandate ?? mandatePayload?.mandate ?? {};
        const versionTag = runState.research_policy?.plan_version;
        const opportunity = versionTag===OPPORTUNITY_VERSION;
        const planStudy = runState.research_study === STUDY && (versionTag === PLAN_VERSION || opportunity);
        if (versionTag && !planStudy) throw new Error("Incompatible plan version");
        const study = runState.research_study === STUDY && !planStudy;
        const readOnly = Boolean(runState.research_study);
        const scheduledArm = runState.scheduled_slot && runState.label === "close" &&
          runState.close_trial?.arm === runState.research_study && [STUDY,"consensus-watch-v1"].includes(runState.research_study);
        if ((process.env.ATA_READONLY_STUDY && process.env.ATA_READONLY_STUDY !== runState.research_study) ||
            (readOnly && (normalizedMarket !== "us" || submit || runState.submit ||
             (runState.scheduled_slot ? !scheduledArm : !(study || planStudy)) || !collectShared || policy || uniformOutput))) {
          throw new Error("Incompatible or submittable study configuration");
        }
        const liveReview = runState.scheduled_slot && normalizedMarket==="us" && !readOnly && collectShared &&
          !researchBriefs && !policy && !uniformOutput;
        const six = runState.research_policy?.entry_policy===SIX_US;
        if (six && (!liveReview || !submit || !runState.submit || runState.label==="close"))
          throw new Error("Six-strategy entries require scheduled US paper research");
        const schemas = opportunity ? opportunitySchemas(WORKFLOW_AGENT_SCHEMAS,runState.research_policy.plan_revision>=4) : planStudy ? planSchemas(WORKFLOW_AGENT_SCHEMAS) : study ? studySchemas(WORKFLOW_AGENT_SCHEMAS) :
          liveReview ? structuredClone(WORKFLOW_AGENT_SCHEMAS) : WORKFLOW_AGENT_SCHEMAS;
        // The four ballots share one schema in the clone. Keep manual and study contracts unchanged.
        if (liveReview && !six) Object.assign(schemas.trader.properties,{
          prerequisite: {type:"string"},
          entry_status: {type:"string",enum:["support","reserve","pending","veto"]},
          future_event_date: {type:"string"}
        });
        const skill = six ? strategySkill() : null;
        const scoredRoles = six ? analystSchemas(schemas.baseResearch) : undefined;
        if (six) {
          configureStrategySchemas(schemas);
          for (const schema of Object.values(scoredRoles)) assertObjectJsonSchema(schema);
        }
        if (study || liveReview || planStudy) for (const schema of Object.values(schemas)) assertObjectJsonSchema(schema);
        const cachedScripts = planStudy ? planScripts(cacheWorkflowScripts(schemas),schemas,opportunity?checkedPlans:null) :
          !study && !liveReview ? baselineScripts : researchBriefs ? briefWorkflowScripts(schemas)
          : cacheWorkflowScripts(schemas, {singleBase:singleConversationBaseResearch,scoredRoles});
        const audit = checkpoints.screening?.result ?? screeningAudit ?? runState.screening?.audit;
        const scheduledReview = runState.scheduled_slot && normalizedMarket === "us" && audit?.selection_version === 4;
        if (six && (!scheduledReview || audit.strategy_screen?.version!==SIX_US ||
          (targets.length && audit.quote_health?.blocked!==false))) throw new Error("Missing or blocked US strategy screen");
        if (audit?.quote_health?.blocked) warnings.push("行情覆盖不足，仅复核持仓 / Insufficient verified quotes, holdings only.");
        // Keep historical comparisons and the control arm on their frozen protocol.
        const independent = study || (opportunity && runState.research_policy.plan_revision>=4) ||
          (liveReview && scheduledReview);
        const positions = scheduledReview ? holdingContext(holdings, targets, audit) : [];
        const positionSymbols = positions.map(p => p.symbol);
        const holdingReview = positions.length ? {
          instructions:six ? "原持仓逐股核对成本、现价和风险。报价缺失选 hold。比较持有、部分减仓与清仓，清仓须有持有逻辑破坏的可核实依据。未来催化填写 future_event_date（YYYY-MM-DD）。" :
            "对下列原持仓逐只独立复核，逐股返回 HOLD 或 SELL。核查成本、现价和风险变化。仅在证据充分且有明确减仓理由时给出 SELL 与目标权重，报价缺失则 HOLD。禁止加仓、做空或编造事实。逐项比较持有、部分减仓、清仓。仅波动或集中度增加时优先比较部分减仓，说明保留仓位和再评估条件。清仓应说明持有逻辑破坏的可验证事实。SELL 的 target_weight 是剩余目标权重，0 表示清仓。未来催化填写 future_event_date（YYYY-MM-DD），与行情日冲突须先核实。",
          positions:independent ? positions.map(({previous,...current})=>current) : positions,
        } : undefined;
        const memory = independent ? [] : (previousPayload?.runs ?? []).filter((row) => !row.research_study && row.cycle_id !== cycleId).slice(0, Number(workflowConfig.memory_entries_per_role ?? 6)).map((row) => ({decisions:row.decisions??[],warnings:row.warnings??[],completed_at:row.completed_at}));
        const minimumAnalysts = Object.keys(ROLE_INSTRUCTIONS).length;
        const minimumCitations = Math.max(1, Number(workflowConfig.minimum_citations ?? 1));
        const requireCitations = workflowConfig.require_citations !== false;

        const savedStages = STAGES.filter(stage => checkpoints[stage]?.result !== undefined);
        for (const stage of savedStages) {
          const previousBrief = checkpoints[stage].research_format === BRIEF_FORMAT;
          if (previousBrief !== researchBriefs) throw new Error(message("workflow.the.brief.contract.cannot.change.within.a.round.use.a.new.cycle.id"));
          const previousThinking = checkpoints[stage].research_thinking === THINKING_POLICY;
          if (previousThinking !== selectiveFastThinking) throw new Error(message("workflow.the.research.thinking.policy.cannot.change.within.a.round.use.a.new.cycle.id"));
        }
        const context = researchBriefs ? briefContext({ portfolio, mandate, targets, researchRounds, riskRounds }) : null;
        const restoredBriefs = researchBriefs && savedStages.length ? (await client.get("/api/analysis/evidence?cycle_id=" + encodeURIComponent(cycleId) + "&stage=research_briefs"))?.evidence : null;
        if (researchBriefs && savedStages.length && (restoredBriefs?.format !== BRIEF_FORMAT || restoredBriefs.context !== context)) throw new Error(message("workflow.brief.archive.is.missing.or.account.mandate.changed.use.a.new.cycle.id"));
        if (researchBriefs && savedStages.some(stage => !Array.isArray(restoredBriefs?.stages?.[stage]) || (stage !== "base_research" && restoredBriefs.errors?.[stage]?.length))) throw new Error(message("workflow.completed.stage.brief.archives.are.incomplete.use.a.new.cycle.id"));
        const briefRun = researchBriefs ? { bundle: restoredBriefs ?? {format:BRIEF_FORMAT,context,stages:{},facts:[]} } : null;

        const inheritedRegistry = Object.values(checkpoints).flatMap(row => row?.evidence_registry ?? []);
        if (policy) {
          gateway = new ResearchGateway({ cycleId, market: normalizedMarket, symbols: targets, signal: exec.signal, mode: researchPolicy });
          gateway.portfolio = portfolio; gateway.mandate = mandatePayload;
          gateway.stageResults = {};
          // These reads already happened at admission. The same response shapes
          // seed the gateway; a child does not start a second independent client.
          await gateway.read("investment_portfolio", { market: normalizedMarket }, () => portfolio, { prefetch: true });
          await gateway.read("investment_mandate", {}, () => mandatePayload, { prefetch: true });
          for (const current of evidenceIndex(gateway.archive)) {
            const previous = inheritedRegistry.filter(row => row.source === current.source && !row.symbol);
            if (previous.some(row => row.data_version !== current.data_version)) throw new Error(message("workflow.account.or.mandate.changed.the.old.verdict.cannot.be.reused.analyze.again.with.a"));
          }
        }
        const registry = () => [...new Map([...inheritedRegistry, ...evidenceIndex(gateway?.archive ?? [])].map(row => [row.id, row])).values()];
        const policyRun = policy ? { policy, gateway, strict:strictEvidence, symbols: targets, registry,
          validate: (stage, value, task) => { if (strictEvidence) validateStage(stage, value, WORKFLOW_AGENT_SCHEMAS,
            task.holdingReview ? [...targets,...positionSymbols] : targets, registry(), task); } } : null;
        const runStage = async (stage, script, args, maxAgents, beforeCheckpoint, capture) => {
          args.output_language = runState?.output_language ?? "zh";
          const legacyStudy = opportunity && (runState.research_policy.plan_revision ?? 1) < 3;
          if (!legacyStudy) args.evidenceInstructions = evidenceInstructions(stage,independent);
          if (independent) {
            args.independent=true;
            if (args.portfolio) args.portfolio=accountFacts(args.portfolio);
            if (args.holdings) args.holdings=Object.fromEntries(Object.entries(args.holdings).map(([s,h])=>[s,positionFacts(h)]));
            if (stage==="base_research" && args.packets) {
              args.packets=Object.fromEntries(Object.entries(args.packets).map(([s,p])=>
                [s,{...p,memory:[],holding:null,mandate:{}}]));
            }
            if (stage==="research_debate") {
              args.research=args.research.map(six ? strategyFacts : observationFacts);
              args.entries=Object.fromEntries(Object.entries(args.entries??{}).map(([s,e])=>[s,quoteFacts(e,args.marketFacts?.[s])]));
            }
          }
          if (planStudy) {
            args.planVersion=versionTag;
            if (opportunity && args.mandate) {
              const {min_confidence,three_vote_size_pct,...studyMandate}=args.mandate;
              args.mandate=studyMandate;
            }
            args.roleStudy=(opportunity?opportunityInstructions:planInstructions)(runState.research_policy.plan_examples !== false, legacyStudy);
            args.allowUnmappedRole=true;
            if (stage==="base_research") {
              args.packets=Object.fromEntries(Object.entries(args.packets).map(([symbol,p])=>[symbol,opportunity?opportunityPacket(p):researchPacket(p)]));
              args.memory=[];
            }
          } else if (study) args.roleStudy = studyInstructions(mandate.profile);
          else if (scheduledReview && liveReview) args.roleStudy = ROLE_TASKS;
          if (independent) {
            const tasks={...factTasks};
            if (six) tasks.trader="核验策略对应的事件、财报、量价和数据异常，区分事实与假设。目标和失效价由程序提供。";
            if (opportunity) {
              // Keep plan schema requirements while dropping action examples on ballots.
              for (const id of ["research-manager","risk-manager"]) tasks[id]+=args.roleStudy[id];
              tasks.trader="核对各方案的时机、第一道阻力与当前报价。";
            } else if (study) {
              tasks["research-manager"]=ROLE_TASKS["research-manager"];
              for (const id of ["trader","portfolio-draft","risk-manager","portfolio-manager"])
                tasks[id]+=" "+studyBallotInstructions(mandate.profile);
            }
            args.roleStudy={...args.roleStudy,...tasks};
            if (skill) {
              if (stage==="base_research") args.evidenceInstructions=skill.analysts;
              else for (const role of ["bull","bear","research-manager","risk-aggressive","risk-neutral","risk-conservative"]) {
                if (args.evidenceInstructions[role]) args.evidenceInstructions[role]+="\n"+skill.common;
              }
            }
          }
          if (scheduledReview && !readOnly) args.allowUnmappedRole = true;
          if (args.mandate && !holdingsOnly && !planStudy) {
            args.voteInstructions = voteInstructions(args.mandate);
            if (scheduledReview && runState.research_policy && !study) args.voteInstructions += "已决定等待具体价位时，补记 watch_direction（向上突破 above、向下回落 below）、watch_expiry_days（交易日）与 invalidation（失效条件）。缺少依据不猜填。";
          }
          if (scheduledReview && !readOnly && args.voteInstructions) {
            args.voteInstructions += " 现价可买填 entry_status=support，普通保留 reserve 且 buy_veto=false，必要前提 pending 并写 prerequisite，明确反对 veto，后二者 buy_veto=true。行动信心与行情方向分开。用证据确定价格后复核双边各0.1%滑点后收益风险至少1.5。到价、突破、卖后反弹只触发重查，不能沿用旧批准。突破观察须有收盘和前20个完整交易日均量确认，回踩须有企稳依据。缺乏依据可放弃，不编造触发价或事件。";
          }
          if (independent && !holdingsOnly && ["portfolio_draft","risk_review","final_decision"].includes(stage)) {
            args.voteInstructions=(args.voteInstructions??"")+ballotTask;
          }
          if (six && stage !== "base_research") {
            args.voteInstructions = skill.decision;
            const individual = stage === "research_debate";
            const stocks = individual ? args.research : args.recommendations;
            args.strategyRoster = {
              useIntent:true,
              candidates:stocks.map(stock => stock.symbol),
              held:individual ? [] : positionSymbols,
              ids:Object.fromEntries(stocks.map(stock => [stock.symbol, [...new Set(stock.analyses
                .flatMap(a => a.evidence ?? []).filter(e => e?.source && e.claim && e.id).map(e => e.id))]])),
            };
            if (!individual) maxAgents++; // one bounded follow-up for this manager only
          }
          if (holdingsOnly && ["base_research","research_debate"].includes(stage)) {
            if (!checkpoints[stage]) checkCancellation(await saveRunState(client, "/api/analysis/runs/update", {
              cycle_id:cycleId,stage,event:"checkpoint",result:[],agents_started:0,
            }));
            return [];
          }
          if (policy) args.evidence_registry = registry();
          if (briefRun) args.brief_facts = briefRun.bundle.facts;
          const saved = checkpoints[stage]?.result;
          if (saved !== undefined) {
            const restored = (await client.get("/api/analysis/evidence?cycle_id=" + encodeURIComponent(cycleId) + "&stage=" + stage).catch(() => null))?.evidence ?? ((researchRoles || researchBriefs) ? null : saved);
            if (restored == null) throw new Error(message("workflow.full.research.archives.are.missing.lossless.resume.is.unavailable.resolve.this.i"));
            const value = researchBriefs ? restored : compact(restored);
            requireCompleteStage(stage, value, args, undefined, !briefRun && !policyRun?.strict);
            policyRun?.validate(stage, value, args);
            if (gateway) gateway.stageResults[stage] = value;
            return value;
          }
          return executeStage(ctx, client, exec, activeRuns, cycleId, stage,
            uniformOutput ? uniformScript(script, WORKFLOW_AGENT_SCHEMAS) : script, args, maxAgents, policyRun, briefRun, thinking, meter,
            runState.scheduled_slot ? beforeCheckpoint : undefined, capture);
        };
        await saveRunState(client, "/api/analysis/runs/update", {cycle_id:cycleId,stage:"data_preparation",event:"stage_start"});
        const factsFor=p=>opportunity?opportunityPacket(p).market_facts:researchPacket(p).market_facts;
        let frozen;
        const skipped=[];
        if (opportunity) {
          // Freeze rejected candidates as well. Never refill a historical sample on retry.
          const rechecks=new Map(audit?.opportunity_rechecks?.map(x=>[x.symbol,x]));
          const screen=p=>{
            const packet=opportunityPacket(p), result=prefilter(packet);
            if (holdings[p.symbol]) return {...result,passed:false,reason:"existing_holding"};
            const alert=rechecks.get(p.symbol);
            return alert && !packet.market_facts.error ?
              {...result,passed:true,reason:"trigger_reanalysis",review_alert:{
                plan_id:alert.plan_id,observed_at:alert.at,observed_price:alert.price,
                needs_new_plan:!!alert.needs_new_plan}} : result;
          };
          if (checkpoints.data_preparation || checkpoints.base_research || runState.automatic_retry) {
            frozen=(await client.get("/api/analysis/evidence?cycle_id="+encodeURIComponent(cycleId)+"&stage=shared_research")
              .catch(error=>{
                if (!checkpoints.data_preparation && !checkpoints.base_research && !runState.started_agents &&
                    String(error).includes("HTTP 404:")) return null;
                throw error;
              }))?.evidence;
            if (!frozen && (checkpoints.data_preparation || checkpoints.base_research || runState.started_agents))
              throw new Error("Cannot resume without the original study inputs");
          }
          frozen??=await collectResearchPackets(ctx,client,targets,normalizedMarket,{researchRoles,screen,signal:exec.signal,
              outputLanguage:runState.output_language??"zh"});
          if (targets.some(s=>frozen?.[s]?.symbol!==s || typeof frozen[s].screening?.passed!=="boolean"))
            throw new Error("Missing frozen opportunity screen");
          const receipt=await client.post("/api/analysis/runs/archive",{cycle_id:cycleId,stages:{shared_research:frozen}},{timeoutMs:120000});
          if (!receipt?.archive_dir) throw new Error("Opportunity archive unavailable");
          for (const s of targets) {
            const screen=frozen[s].screening;
            if (!screen.passed) skipped.push({symbol:s,action:"WATCH",target_weight:0,confidence:0,
              study_only:true,screening:screen,reason:"初筛未通过 / "+screen.reason,evidence_ids:[],
              entry_review:{price:screen.price,time:screen.time},buy_consensus:{votes:null,blockers:[screen.reason],first_blocker:screen.reason}});
          }
          targets=targets.filter(s=>frozen[s].screening.passed);
          portfolio=studyAccount(account,frozen[targets[0]]?.screening.time?.slice(0,10),audit?.holding_reviews);
          if (!targets.length && !positions.length) {
            const result={decisions:skipped,policy_version:versionTag,raw_final_votes:[]};
            const saved=await saveRunState(client,"/api/analysis/runs/update",{cycle_id:cycleId,stage:"final_decision",
              event:"execution_ready",result,decisions:skipped,warnings});
            checkCancellation(saved);
            await client.post("/api/analysis/runs/archive",{cycle_id:cycleId,stages:{final_decision:result}});
            return {...summarize(saved.analysis),decisions:skipped,execution:{status:"study_only"},study:runState.research_study};
          }
          if (!targets.length) holdingsOnly=true;
        }
        const validateBase = (rows,expected = targets) => validBaseResearch(study ? rows.map(row => ({...row,
          analyses:(row.analyses ?? []).filter(a => a && Number.isFinite(a.evidence_quality) &&
            a.evidence_quality >= 0 && a.evidence_quality <= 1 &&
            (a.stance !== "neutral" || ["missing","offsetting","immaterial"].includes(a.neutral_reason)))
        })) : rows, minimumAnalysts, minimumCitations, requireCitations, expected);
        const serial = scheduledReview && process.env.ATA_SERVER_MODE === "1" && !holdingsOnly &&
          collectShared && !policy && !researchBriefs && !uniformOutput && !singleConversationBaseResearch &&
          !checkpoints.research_debate && (!checkpoints.base_research || runState.automatic_retry);
        let stream;
        const baseMeter = {agents:0}, debateMeter = {agents:0};
        const commitSerial = async (stage, value, agents) => {
          exec.signal?.throwIfAborted();
          const result = compact(value);
          checkCancellation(await saveCheckpoint(client, {cycle_id:cycleId,stage,result,archives:{[stage]:value},
            agents_started:agents,evidence_count:evidenceCount(result),
            ...(thinking ? {research_thinking:THINKING_POLICY} : {})}));
          return result;
        };
        if (serial) {
          const revision=runState.research_policy?.plan_revision;
          const planTag=versionTag + (revision ? "-r"+revision : "");
          const version = JSON.stringify([planStudy ? planTag + (runState.research_policy.plan_examples===false ? "-plain" : "-examples") : independent ? "stock-v2-blind" : "stock-v1",audit.selection_strategy,audit.generated_at,runState.research_study,
            runState.output_language,researchRounds,mandate,Object.entries(holdings).map(([s,h])=>[s,h.shares,h.costPrice])]);
          const restore = runState.automatic_retry ? (await client.get("/api/analysis/evidence?cycle_id=" +
            encodeURIComponent(cycleId) + "&stage=stock_progress").catch(error=>{
              if (String(error).includes("HTTP 404:")) return null;
              throw error;
            }))?.evidence : null;
          if ((restore || checkpoints.base_research) && restore?.version !== version) throw new Error("Cannot resume with changed holdings or mandate");
          stream = await researchSerial({symbols:targets,cycle:cycleId,version,restore,
            check:async () => {
              exec.signal?.throwIfAborted();
              checkCancellation(await client.get("/api/analysis/run?cycle_id="+encodeURIComponent(cycleId)));
            },
            minimumTime:()=>!process.env.ATA_ROUND_DEADLINE_MS || Number(process.env.ATA_ROUND_DEADLINE_MS)-Date.now()>360000,
            collect:async symbol=>frozen?.[symbol]??(await collectResearchPackets(ctx,client,[symbol],normalizedMarket,{
              memory:study || planStudy ? [] : memory, mandate:study || planStudy ? {} : mandate, holdings:study || planStudy ? {} : holdings,
              researchRoles,outputLanguage:runState.output_language ?? "zh",signal:exec.signal}))[symbol],
            base:async (symbol,packet,roles=Object.keys(ROLE_INSTRUCTIONS)) =>
              (await runStage("base_research",cachedScripts?.base_research ?? BASE_RESEARCH_SCRIPT,
                {symbols:[symbol],market:normalizedMarket,roles,role_instructions:ROLE_INSTRUCTIONS,
                memory,packets:{[symbol]:packet},research_roles:researchRoles},roles.length,undefined,baseMeter))?.[0],
            validate:(row,symbol)=>validateBase([row],[symbol]).coverage[0],
            debate:async (row,packet)=>(await runStage("research_debate",cachedScripts?.research_debate ?? RESEARCH_DEBATE_SCRIPT,
              {research:[row],mandate,holdings,rounds:researchRounds,
                ...(planStudy||independent?{marketFacts:{[row.symbol]:planStudy ? factsFor(packet) : marketFacts(packet)}}:{}),entries:{[row.symbol]:entryContext(row.symbol,
                packet,audit.candidates?.find(x=>x.symbol===row.symbol))}},2*researchRounds+2,undefined,debateMeter))?.[0],
            save:async state=>{
              const receipt = await saveRunState(client,"/api/analysis/runs/archive",{cycle_id:cycleId,stages:{stock_progress:state}});
              if (!receipt?.archive_dir) throw new Error("Stock checkpoint was not persisted");
            }
          });
          if (stream.skipped.length) warnings.push("临近时限，未完成研究，仅记录观察 / Deadline: "+stream.skipped.join(", "));
          if (!Object.keys(stream.debates).length) throw new Error("No usable individual debates / 无有效个股辩论");
        }
        const packets = frozen ?? stream?.packets ?? (collectShared && checkpoints.base_research?.result && (researchRoles || researchBriefs || study || planStudy || (scheduledReview && collectShared && !holdingsOnly))
          ? (await client.get("/api/analysis/evidence?cycle_id=" + encodeURIComponent(cycleId) + "&stage=shared_research").catch(() => null))?.evidence
          : collectShared && !checkpoints.base_research?.result
          ? await collectResearchPackets(ctx, client, targets, normalizedMarket, { memory:study || planStudy ? [] : memory, mandate:study || planStudy ? {} : mandate, holdings:study || planStudy ? {} : holdings, researchRoles, outputLanguage:runState.output_language ?? "zh", signal: exec.signal,
            ...(policy ? { read: (tool, args, symbol) => policy.prefetch(gateway, tool, args, exec.signal, symbol, exec.agent) } : {}) })
          : undefined);
        if (gateway) gateway.packets = packets;
        if ((researchRoles || researchBriefs || study || planStudy || (scheduledReview && collectShared && !holdingsOnly)) && checkpoints.base_research?.result && !packets) throw new Error(message("workflow.shared.original.research.material.is.missing.lossless.resume.is.unavailable.use."));
        if (packets && !frozen) {
          // Preserve the full normalized inputs before model prompts shorten
          // verbose text. Provider choice, source dates and gaps remain auditable.
          try {
            const archive = await client.post("/api/analysis/runs/archive", { cycle_id: cycleId, stages: { shared_research: packets } }, { timeoutMs: 120000 });
            if (archive.archive_dir === null) warnings.push(message("workflow.shared.evidence.archive.was.not.written.traceability.is.incomplete"));
          } catch { warnings.push(message("workflow.shared.evidence.archive.request.failed.traceability.is.incomplete")); }
        }
        if (collectShared) checkCancellation(await client.get("/api/analysis/run?cycle_id=" + encodeURIComponent(cycleId)));
        await saveRunState(client, "/api/analysis/runs/update", {cycle_id:cycleId,stage:"data_preparation",event:"checkpoint",result:{symbols:targets}});
        const base = stream && !checkpoints.base_research
          ? await commitSerial("base_research",Object.values(stream.bases),baseMeter.agents)
          : await runStage("base_research",(singleConversationBaseResearch ? cachedScripts?.base_research_single : null) ?? cachedScripts?.base_research ?? BASE_RESEARCH_SCRIPT,{symbols:targets,market:normalizedMarket,roles:Object.keys(ROLE_INSTRUCTIONS),role_instructions:ROLE_INSTRUCTIONS,memory,packets,research_roles:researchRoles},targets.length*4, rows => {
          if (!validateBase(rows).coverage.some(row => row.analyses.length)) throw new Error(message("workflow.no.usable.base.research"));
        });
        const validation = validateBase(base);
        const successRatio = targets.length ? validation.good.length / targets.length : null;
        const incomplete = validation.coverage.filter(row => row.missing_roles.length > 0);
        const coverageNotes = new Map(incomplete.map(row => [row.symbol, message("workflow.base.research.coverage.note", {
          symbol: row.symbol,
          completed: row.analyses.length,
          missing: row.missing_roles.map(role => message("workflow.base.research.role." + role)).join(", "),
          percent: 100 * row.confidence_multiplier,
        })]));
        warnings.push(...coverageNotes.values());
        const research = validation.coverage.filter(row => row.analyses.length > 0);
        if (!research.length && !holdingsOnly) throw new Error(message("workflow.no.usable.base.research"));
        const facts = planStudy || independent ? Object.fromEntries(targets.map(symbol=>
          [symbol,planStudy ? factsFor(packets?.[symbol]) : marketFacts(packets?.[symbol]??{})])) : undefined;
        const entries = (scheduledReview || study || planStudy) && packets ? Object.fromEntries(targets.map(symbol => [symbol,
          entryContext(symbol, packets?.[symbol], audit?.candidates?.find(row => row.symbol === symbol))])) : undefined;

        const debate = stream
          ? await commitSerial("research_debate",Object.values(stream.debates),debateMeter.agents)
          : await runStage("research_debate",cachedScripts?.research_debate ?? RESEARCH_DEBATE_SCRIPT,{research,mandate,holdings,entries,marketFacts:facts,rounds:researchRounds},research.length*(2*researchRounds+2));
        const proposals = debate.filter(row => row.symbol === row.trader?.symbol &&
          (!study || (["bullish","neutral","bearish"].includes(row.manager?.direction) &&
            Number.isFinite(row.manager?.evidence_quality) && row.manager.evidence_quality >= 0 &&
            row.manager.evidence_quality <= 1 && ["normal","probe","wait","pass"].every(k => row.trader.alternatives?.[k]?.trim()))))
          .map(row => row.trader);
        const debated = new Set(proposals.map(row => row.symbol));
        const complete = validation.good.filter(row => debated.has(row.symbol));
        for (const row of validation.good.filter(row => !debated.has(row.symbol))) {
          const note = row.symbol + (runState.output_language === "en" ? " incomplete debate, watch only." : " 辩论结果缺失或代码不符，仅观察。");
          coverageNotes.set(row.symbol, note);
          warnings.push(note);
          incomplete.push(row);
        }
        const completeSymbols = new Set(complete.map(row => row.symbol));
        const actionable = proposals.filter(row => completeSymbols.has(row.symbol));
        const bySymbol = new Map(normalizedDecisions(proposals, research.map(row => row.symbol), []).map(row => [row.symbol, row]));
        const observations = incomplete.map(row => {
          const proposal = bySymbol.get(row.symbol);
          const note = coverageNotes.get(row.symbol);
          return {
            symbol: row.symbol, action: "WATCH", target_weight: 0,
            confidence: (proposal?.confidence ?? 0) * row.confidence_multiplier,
            reason: [note, proposal?.reason].filter(Boolean).join(" ").slice(0, 1000),
            evidence_ids: proposal?.evidence_ids ?? [],
            buy_consensus:{votes:null,first_blocker:row.missing_roles.length ? "missing_coverage" : "missing_debate",
              blockers:[row.missing_roles.length ? "missing_coverage" : "missing_debate"], missing_roles:row.missing_roles},
          };
        });
        const recommendations = [...actionable, ...observations];
        const plans = six ? strategyScenarios(research,entries,strategyFacts) :
          planStudy ? complete.map(row=>blindInput(row,facts[row.symbol],
          debate.find(d=>d.symbol===row.symbol)?.plans ?? [],independent)) :
          independent ? priceScenarios(research,entries,proposals,facts) : recommendations;
        const draft = await runStage("portfolio_draft",cachedScripts?.portfolio_draft ?? PORTFOLIO_SCRIPT,{portfolio,mandate,recommendations:plans,holdingReview},1);
        const risk = await runStage("risk_review",cachedScripts?.risk_review ?? RISK_SCRIPT,{draft:planStudy||independent?undefined:draft,portfolio,mandate,recommendations:plans,research:independent || planStudy ? [] : research,holdingReview,rounds:riskRounds},3*riskRounds+1);
        const finalResult = await runStage("final_decision",cachedScripts?.final_decision ?? FINAL_SCRIPT,{risk:independent || opportunity ? undefined : planStudy ? riskLimits(risk) : risk,draftVotes:independent || planStudy ? undefined : draft.decisions,recommendations:plans,mandate,holdingReview,portfolio:independent || planStudy ? portfolio : undefined},1, value => {
          // A missing response must not become an irreversible WATCH checkpoint.
          // An explicit HOLD/WATCH or a round of evidence-only observations is valid.
          const required = holdingsOnly ? new Set(positionSymbols) : completeSymbols;
          if (six && value.strategy_coverage) return; // unresolved symbols fail closed individually
          if (required.size && !value.decisions.some(row => required.has(row?.symbol)
              && ["BUY","SELL","HOLD","WATCH"].includes(row.action))) {
            throw new Error(message("workflow.required.stage.roles.returned.incomplete.results") + "final_decision");
          }
        });
        const english = runState.output_language === "en";
        if (six) {
          for (const [name, result] of [["portfolio_draft",draft],["risk_review",risk.manager],["final_decision",finalResult]]) {
            const coverage = result.strategy_coverage;
            if (coverage?.repaired.length) warnings.push(name + (english ? " retried missing votes for " : " 已补齐意见 ") + coverage.repaired.join(", "));
            if (coverage?.missing.length) warnings.push(name + (english ? " incomplete votes, no trade for " : " 复核意见缺失或重复，不交易 ") + coverage.missing.join(", "));
          }
        }
        const reviewed = six ? complete.map(stock=>strategyDecision({stock,english,
          candidate:audit.candidates.find(c=>c.symbol===stock.symbol),context:entries[stock.symbol],
          layers:[actionable,draft.decisions,risk.manager.decisions,finalResult.decisions],
          policy:runState.research_policy,held:!!holdings[stock.symbol]})) :
          opportunity ? reviewOpportunities(complete.map(stock=>({stock,entries,mandate,english,
          facts:facts[stock.symbol],
          // Use the complete manager plan for enforcement, never the blind prompt projection.
          plans:debate.find(d=>d.symbol===stock.symbol)?.plans ?? [],sides:debate.find(d=>d.symbol===stock.symbol)?.sides,
          layers:[actionable,draft.decisions,risk.manager.decisions,finalResult.decisions]})),portfolio,runState.research_policy) :
          planStudy ? complete.map(stock=>decidePlans({stock,
          plans:plans.find(p=>p.symbol===stock.symbol).plans,entries,mandate,english,review:reviewDecisions,
          layers:[actionable,draft.decisions,risk.manager.decisions,finalResult.decisions]})) :
          reviewDecisions(finalResult?.decisions, complete, actionable, draft, risk, mandate, english, study);
        const exits = reviewHoldings(positions, draft, risk, finalResult?.decisions, pctValue(mandate?.min_confidence,.60), english);
        const decisions = [
          ...exits.filter(row => row.action === "SELL"),
          ...(entries && !planStudy && !six ? reviewed.map(row => entryReview(row, entries[row.symbol], proposals.find(p => p.symbol === row.symbol), english, Boolean(scheduledReview && !readOnly), [draft.decisions,risk.manager.decisions,finalResult.decisions])) : reviewed),
          ...observations, ...skipped, ...exits.filter(row => row.action !== "SELL"),
        ];
        if (independent) for (const [i,row] of decisions.entries()) {
          if (entries?.[row.symbol]) decisions[i]=decisionDiagnostics(row,entries[row.symbol]);
        }
        if (six) for (const row of observations) {
          const plan=audit.candidates.find(c=>c.symbol===row.symbol)?.strategy_entry;
          if (plan) row.strategy_entry={version:SIX_US,day:plan.day,arms:plan.signals.map(s=>s.arm),blocker:row.buy_consensus.first_blocker};
        }
        if (six) {
          const cards = new Map(validation.coverage.map(stock=>[stock.symbol,strategyScorecard(stock)]));
          for (const row of decisions) {
            if (row.buy_consensus && cards.has(row.symbol)) row.buy_consensus.scorecard=cards.get(row.symbol);
          }
        }
        const summary = six ? (english?"Paper strategy decisions: ":"模拟策略决策 ")+
          decisions.map(r=>r.symbol+" "+r.action).join(", ") : finalResult.summary;
        const reviewedResult = {...finalResult, decisions, summary,
          ...(six ? {model_review:finalResult.summary} : {}),
          ...(scheduledReview || study || planStudy ? {raw_final_votes:finalResult.decisions, policy_version:six ? SIX_US : planStudy ? versionTag : study ? STUDY : runState.research_policy?.version} : {})};
        // Keep the raw final vote intact until ready is durable. A retry must never
        // take an already discounted probe as input and scale it a second time.
        // Persist the final decisions FIRST and enter ready_for_execution:
        // the engine canonicalizes the decisions, computes the decision
        // fingerprint and stores both. A later submission bound to this
        // cycle_id must carry exactly this content.
        const readyPayload = await saveRunState(client, "/api/analysis/runs/update",{cycle_id:cycleId,stage:"final_decision",event:"execution_ready",decisions,warnings,result:compact(reviewedResult),...(researchBriefs ? {research_format:BRIEF_FORMAT} : {}),...(thinking ? {research_thinking:THINKING_POLICY} : {})});
        checkCancellation(readyPayload);
        try {
          await client.post("/api/analysis/runs/archive", { cycle_id: cycleId, stages: { final_decision: reviewedResult } }, { timeoutMs: 120000 });
        } catch { /* the report will still use the canonical run decisions */ }
        const readyRun = readyPayload?.analysis ?? {};
        if (readOnly) return {...summarize(readyRun), decisions, warnings, execution:{status:"study_only"}, study:runState.research_study};
        let execution = {status:"not_submitted",reason_code:"RESEARCH_NOT_SUBMITTED",reason:message("research.notSubmitted")};
        if (submit) {
          // Autonomous scheduling: ready_for_execution + submit=true is the
          // one path that may execute. The engine verifies the fingerprint
          // against the ready record, applies hard risk controls and the
          // paper broker, and its execution receipt (same atomic write as
          // the account mutation) guarantees exactly-once fills; the bound
          // run is finalized by the engine.
          const submitted = await submitReadyRun(client, readyRun, safeLabel, String(summary ?? message("workflow.full.multi.role.analysis.completed")).slice(0,1800));
          return {...summarize(submitted.run),decisions,warnings,execution:submitted.execution,base_research_success_ratio:successRatio,screening_note:screeningNote,symbols_source:symbolsSource,resumed:Object.keys(checkpoints).length>0};
        }
        // Manual rounds END at ready_for_execution: analysis is done, trading
        // waits for the user's explicit approval on a later submission call.
        return {...summarize(readyRun),decisions,warnings,execution,base_research_success_ratio:successRatio,screening_note:screeningNote,symbols_source:symbolsSource,resumed:Object.keys(checkpoints).length>0};
      } catch (error) {
        if (error instanceof AnalysisCancelled) return {...summarize(error.analysis),done:true};
        if (started) {
          const persisted = (await client.get("/api/analysis/run?cycle_id=" + encodeURIComponent(cycleId)).catch(() => null))?.analysis;
          if (["ready_for_execution", "completed", "cancelled"].includes(persisted?.status)) return {...summarize(persisted),done:true,resumed:true,warning:String(error?.message??error)};
          await saveRunState(client, "/api/analysis/runs/fail", {cycle_id:cycleId,error:String(error?.message??error), ...(warnings.length ? {warnings} : {})}).catch(() => {});
        }
        throw error;
      } finally {
        try {
          const telemetry = await meter.flush(started ? cycleId : undefined);
          if (telemetry.pending_usage_events || telemetry.unattributed_requests || telemetry.status_delivery_failed) console.warn("Analysis usage telemetry incomplete:", JSON.stringify(telemetry));
        } catch (error) { console.warn("Auxiliary delivery failed:", String(error?.message ?? error)); }
        if (gateway) {
          try { gateway.close(); } catch (error) { console.warn("Research cleanup failed:", String(error?.message ?? error)); }
          await client.post("/api/analysis/runs/archive", { cycle_id: cycleId, stages: { ...(gateway.packets ? { shared_research: gateway.packets } : {}), tool_policy: { ...gateway.summary(), evidence: gateway.archive } } }).catch(() => {});
        }
      }
    }),
    {timeoutMs:1800000},
  );

  registerTool(
    ctx,
    "investment_analysis_status",
    "查询固定分析流程轮次（investment_analysis_workflow 启动）的实时状态：阶段、检查点、Agent 进度与最终决策/成交。轮询直到分析完成、失败或停止，再向用户总结。",
    {
      cycle_id:{type:"string",description:"轮次幂等键；留空返回最近一次轮次"},
      market:{type:"string",description:"可选：只查某市场最近的轮次（cn/hk/us/etf）"},
      detail:{type:"boolean",description:"显式读取完整检查点与研究明细，默认仅返回必要进度和最终决策",default:false},
    },
    async ({cycle_id, market, detail = false}) => {
      let payload;
      if (cycle_id) {
        payload = await client.get("/api/analysis/run?cycle_id="+encodeURIComponent(cycle_id));
        if (!payload?.ok && payload?.analysis === undefined) throw new Error(payload?.error ?? message("workflow.round.not.found"));
      } else {
        payload = await client.get("/api/analysis/latest"+(market ? "?market="+encodeURIComponent(String(market).toLowerCase()) : ""));
      }
      const run = payload?.analysis ?? null;
      if (!run) return {status:"none",hint:message("workflow.no.analysis.rounds.yet.start.the.fixed.workflow.with.investment.analysis.workflo")};
      const compactRun = detail ? run : lightweightResults ? analysisSummary(run) : compact(run);
      const terminal = run.status === "completed" || run.status === "failed" || run.status === "ready_for_execution" || run.status === "cancelled";
      let hint;
      if (run.status === "ready_for_execution") {
        hint = message("workflow.analysis.completed.ready.for.execution.present.the.exact.final.decisions.and.wai") + String(run.cycle_id ?? "") + "）。";
      } else if (run.status === "running") {
        hint = message("workflow.round.is.still.running") + String(run.current_stage ?? "preparing") + message("workflow.check.again.later.with.this.tool.do.not.start.a.duplicate.round");
      } else if (run.status === "failed") {
        hint = message("workflow.round.failed") + String(run.error ?? message("workflow.unknown.error")) + message("workflow.saved.checkpoints.are.retained.report.the.error.first.resume.with.the.same.cycle");
      } else if (run.status === "cancelled") {
        hint = message("workflow.round.stopped.start.a.new.round.if.a.new.analysis.is.needed");
      } else {
        hint = message("workflow.round.ended") + run.status + message("workflow.summarize.decisions.fills.rejections.and.risks.do.not.submit.trades.without.user");
      }
      return {
        ...compactRun,
        done: terminal,
        hint,
      };
    },
    {timeoutMs: 30000},
  );
}

export { STAGES, validBaseResearch, normalizedDecisions, stableCycleId, resolveSymbolsSource, requestIdentity, contentFingerprint };
