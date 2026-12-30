// Private SDK profile. Only closed-set read queries can reach the engine.
import { appendFileSync, existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { execFileSync } from "node:child_process";
const modules = process.env.ATA_NODE_MODULES;
const { defineTool } = await import(pathToFileURL(join(modules, "@deepseek-ai/dsh-tools/lib/index.js")));
export const name = "ata-portfolio-review";
export const inject = ["tools"];

const snap = JSON.parse(readFileSync(process.env.ATA_REVIEW_SNAPSHOT, "utf8"));
const quotes = new Map(snap.quotes.map(q => [q.symbol, q]));
const until = snap.as_of.slice(0, 10);
const log = (file, row) => appendFileSync(file, JSON.stringify(row) + "\n", { mode: 0o600 });
const round = v => Number.isFinite(v) ? Number(v.toFixed(3)) : null;
const url = "http://127.0.0.1:" + Number(process.env.INVESTMENT_API_PORT || 8790) + "/api/";
const calculator = fileURLToPath(new URL("./measurements.py", import.meta.url));
// Fixed program, JSON stdin only. No model-supplied expression, command, path or credential.
function calculate(input) {
  return JSON.parse(execFileSync(process.env.ATA_REVIEW_PYTHON, ["-I","-B","-S",calculator], {
    input:JSON.stringify(input), encoding:"utf8", timeout:5000, env:{LANG:"C.UTF-8"}
  }));
}

function statistics(closes) {
  if (closes.length < 21) return {status:"不足 21 个收盘价，不能计算 20 个交易日的统计"};
  const series = closes.slice(-21);
  const returns = series.slice(1).map((v,i) => v / series[i] - 1);
  const mean = returns.reduce((sum,v) => sum+v,0) / returns.length;
  const variance = returns.reduce((sum,v) => sum+(v-mean)**2,0) / (returns.length-1);
  let peak=series[0], drawdown=0;
  for (const v of series) {
    peak = Math.max(peak, v);
    drawdown = Math.min(drawdown, v/peak-1);
  }
  return {daily_sample_volatility_pct:round(100*Math.sqrt(variance)),
    max_drawdown_pct:round(100*drawdown), positive_days:returns.filter(r=>r>0).length};
}
async function get(path) {
  const res = await fetch(url + path, {headers: {"X-ATA-Token": process.env.ATA_ACCESS_TOKEN},
    redirect: "error", signal: AbortSignal.timeout(25000)});
  if (!res.ok) throw new Error("engine_error");
  const data = await res.json();
  if (!data.ok) throw new Error("engine_error");
  return data;
}

async function history(symbol) {
  const r = await get("market/history?lookback=95&symbol=" + encodeURIComponent(symbol));
  const q = quotes.get(symbol);
  if (r.market !== "us" || r.symbol !== symbol || r.instrument !== "stock" || r.period !== "day")
    throw new Error("identity");
  const rows = r.data.filter(d => d.date < until && d.date <= q.time.slice(0, 10));
  const end = rows.at(-1);
  if (!end || rows.some((d, i) => !Number.isFinite(d.close) || !(d.close > 0) || (i && d.date <= rows[i - 1].date)))
    throw new Error("bad_series");
  const closes = rows.map(d => d.close);
  const ma = n => closes.length >= n ? round(closes.slice(-n).reduce((a, b) => a+b, 0) / n) : null;
  const ret = n => round((end.close / closes.at(-1-n) - 1) * 100);
  const aligned = end.date === q.time.slice(0, 10) && Math.abs(end.close / q.price - 1) < .002;
  return { quote:{source:q.source,time:q.time,price_usd:q.price},
    history_source:r.source, history_degraded:r.degraded, adjusted:r.adjusted, last_day:end.date,
    matches_quote:aligned, last_close:end.close, ma20:ma(20), ma60:ma(60),
    ret5_pct:ret(5), ret20_pct:ret(20), ret60_pct:ret(60),
    stats20:statistics(closes),
    low20_close:rows.length>=20 ? Math.min(...closes.slice(-20)) : null,
    high20_close:rows.length>=20 ? Math.max(...closes.slice(-20)) : null,
    recent10_closes:closes.slice(-10) };
}

async function fundamentals(symbol) {
  const r = await get("research/fundamentals?market=us&symbol=" + encodeURIComponent(symbol));
  if (r.symbol !== symbol || r.market !== "us") throw new Error("identity");
  const periods = r.records.filter(x => x.period_type === "quarter" && x.currency === "USD"
    && /^\d{4}-\d{2}-\d{2}$/.test(x.period_end) && /^\d{4}-\d{2}-\d{2}$/.test(x.disclosed_at)
    && x.period_end <= x.disclosed_at && x.disclosed_at < until)
    .sort((a,b) => b.period_end.localeCompare(a.period_end));
  const units = {revenue:"USD", net_income_parent:"USD",eps_basic:"USD/share",gross_margin_pct:"percent",
    debt_assets_pct:"percent",cash_flow_operating:"USD",net_income:"USD"};
  const metrics = Object.keys(units);
  const invalid = new Set();
  function metric(p, k) {
    const item = p.metrics?.[k];
    if (!item) return null;
    if (item.unit !== units[k] || !Number.isFinite(item.value)
        || (item.period_type && item.period_type !== "quarter")) {
      invalid.add(k);
      return null;
    }
    return item.value;
  }
  const report = {source:r.provider, degraded:r.degraded, status:r.status,
    columns:["period_end","disclosed_at",...metrics], currency:"USD",
    records:periods.map(p => [p.period_end,p.disclosed_at,...metrics.map(k => metric(p,k))])};
  report.invalid_fields = [...invalid];
  report.comparison = calculate({kind:"quarter",financials:report,cutoff:until});
  report.records = report.records.slice(0,6);
  return report;
}

export function apply(ctx) {
  const active = process.env.ATA_REVIEW_MODE === "manager";
  const rows = file => existsSync(file) ? readFileSync(file,"utf8").trim().split("\n").filter(Boolean).map(JSON.parse) : [];
  const past = rows("usage.jsonl");
  const pending = new Map(rows("facts.jsonl").map(r => [r.symbol, Promise.resolve(r)]));
  let requests = past.length, total = past.reduce((a,b) => a+b.tokens,0), accepted = pending.size;
  ctx.on("llm/stream", (options, next) => (async function* () {
    const tools = (options.tools ?? []).map(t => t.name);
    if (tools.some(t => !active || !["company_data","portfolio_weights"].includes(t)))
      throw new Error("Unexpected tool surface");
    if (++requests > (active ? 12 : 2) || total > 280000) throw new Error("Review budget exhausted");
    const started = new Date().toISOString();
    let usage = null, finish = null;
    try {
      for await (const chunk of next()) {
        if (chunk.type === "usage") usage = chunk.usage;
        if (chunk.type === "finish") finish = (chunk.reason ?? chunk.finish)?.kind;
        yield chunk;
      }
    } finally {
      const tokens = ["inputTokens","outputTokens","cacheReadTokens","cacheWriteTokens"]
        .reduce((n,k) => n + (usage?.[k] || 0), 0);
      total += tokens;
      log("usage.jsonl", {model:options.model,tools,finish,usage,tokens,started,ended:new Date().toISOString()});
    }
  })());
  if (!active) return;
  ctx.tools.register(defineTool({
    name:"portfolio_weights",
    description:"以本轮行情和原持仓计算单批计划的总仓位、现金、行业剩余额度、净变化与换手。单位 %，pp 为百分点。每次独立核算，未列股票维持现状。超限仅提示，不改你的判断。无成交、费用、股数取整或交易授权。",
    parameters:{
      profile:{type:"string",required:true,description:"aggressive、neutral 或 conservative"},
      targets:{type:"string",required:true,description:"逗号分隔的 代码=目标总仓位百分数。填 3 代表 3%，0 代表清仓，空字符串查当前。已有仓位勿重复相加。"}
    },
    output:{schema:{type:"object",additionalProperties:true},
      render:(_,data) => [{type:"text", text:JSON.stringify(data)}]},
    async execute({profile,targets}) {
      if (typeof targets !== "string" || targets.length > 512 || !Object.hasOwn(snap.limits,profile))
        return {error:"检查档位及目标格式"};
      const result = calculate({kind:"weights", snapshot:snap, profile, targets});
      if (!result.error) log("weights.jsonl",{result});
      return result;
    }
  }));
  ctx.tools.register(defineTool({
    name:"company_data",
    description:"自主调研美股。一次查 1 至 5 只，累计最多 20 只。日线含 20 日样本波动率与最大回撤。季报 comparison 直接给出同比、环比、毛利率百分点和金额单位，优先引用。注意财务口径、季报时间、行情对齐与备用来源，null 表示缺失。",
    parameters:{symbols:{type:"string",required:true,description:"行情表内的股票代码，英文逗号分隔"}},
    output:{schema:{type:"object",additionalProperties:true},
      render:(_, data) => [{type:"text",text:JSON.stringify(data)}]},
    timeoutMs:145000,
    async execute({symbols}) {
      const codes = [...new Set(symbols.toUpperCase().split(/[,，\s]+/).filter(Boolean))];
      if (!codes.length || codes.length > 5 || codes.some(s => !quotes.has(s)))
        return {error:"限行情表内 1 至 5 个代码"};
      const fresh = codes.filter(s => !pending.has(s));
      if (fresh.length && (past.length || existsSync("original.zh.md"))) return {error:"本次仅可使用已取得的资料"};
      if (accepted + fresh.length > 20) return {error:"超出剩余新股查询数",remaining:20-accepted};
      accepted += fresh.length;
      for (const s of fresh) {
        const job = async () => {
          const [prices, financials] = await Promise.all([
            history(s).catch(() => ({unavailable:true})),
            fundamentals(s).catch(() => ({unavailable:true})),
          ]);
          const row = {symbol:s, prices, financials};
          log("facts.jsonl", row);
          return row;
        };
        // Limit concurrent provider traffic across all tool calls, including parallel calls.
        const result = queue.then(job);
        queue = result.catch(() => {});
        pending.set(s, result);
      }
      log("queries.jsonl", {codes,remaining:20-accepted});
      return {companies:await Promise.all(codes.map(s => pending.get(s))),remaining:20-accepted};
    }
  }));
}

let queue = Promise.resolve();
