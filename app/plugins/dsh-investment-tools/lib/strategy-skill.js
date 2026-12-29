import {readFileSync} from "node:fs";
import {observationFacts} from "./independent-review.js";

const dimensions = {
  fundamentals_analyst:["growth","earnings_quality","valuation"],
  technical_analyst:["trend","volume_price"],
  news_analyst:["events"],
  sentiment_analyst:["sentiment"],
};

// Read once per six-strategy round. DSH copies each scoped plugin into
// profiles/<profile>/node_modules/<scope>/<plugin> and skills into the home.
export function strategySkill(plugin = import.meta.url) {
  const root = new URL(plugin).pathname.includes("/node_modules/") ? "../../../../../../" : "../../../";
  const file = new URL(root + "skills/us-strategy-review/SKILL.md", plugin);
  const text = readFileSync(file,"utf8").replaceAll("\r\n","\n");
  const sections = new Map();
  for (const part of text.split(/^#{2,3} /m).slice(1)) {
    const [key,...lines] = part.split("\n");
    sections.set(key.trim(),lines.join("\n").trim());
  }
  const get = key => {
    if (!sections.get(key)) throw new Error("Missing us-strategy-review section: " + key);
    return sections.get(key);
  };
  const common = get("独立判断");
  const rating = common + "\n" + get("逐项评分");
  const roles = Object.keys(dimensions);
  return {
    common, decision:common + "\n" + get("入场复核"),
    analysts:{
      ...Object.fromEntries(roles.map(role=>[role,rating + "\n" + get(role)])),
      team:rating + "\n" + roles.map(role=>role+" "+get(role)).join("\n"),
    },
  };
}

export function analystSchemas(base) {
  return Object.fromEntries(Object.entries(dimensions).map(([role,keys])=>{
    const scores = {
      type:"object", additionalProperties:false, required:keys,
      properties:Object.fromEntries(keys.map(k=>[k,{oneOf:[
        {type:"integer",enum:[0,1,2,3,4,5,6,7,8,9,10]}, {type:"null"},
      ]}])),
    };
    return [role,{...base, required:[...base.required,"scores"],
      properties:{...base.properties,role:{type:"string",enum:[role]},scores}}];
  }));
}

// Keep the six trial dimensions comparable. Sentiment is an independent
// cross-check. Missing disclosures or legacy archives never imply a 0 or 5.
export function strategyScorecard(stock) {
  const scores = {};
  for (const [role,keys] of Object.entries(dimensions)) {
    const rows = stock.analyses.filter(a=>a.role===role && a.symbol===stock.symbol);
    const row = rows.length === 1 ? rows[0] : null;
    const cited = row?.evidence?.some(e=>e?.id && e.source && e.claim);
    for (const key of keys) {
      const n = row?.scores?.[key];
      scores[key] = cited && Number.isInteger(n) && n>=0 && n<=10 ? n : null;
    }
  }
  const {sentiment,...core} = scores;
  const known = Object.values(core).filter(Number.isInteger);
  const mean = known.length>=3 ? known.reduce((a,b)=>a+b,0)/known.length : null;
  return {scores:core,sentiment,coverage:known.length,
    overall_score:mean===null ? null : Math.round(mean*100)/100,
    stance:mean===null ? "unknown" : mean>5.5 ? "bullish" : mean<4.5 ? "bearish" : "neutral"};
}

export function strategyFacts(stock) {
  return {...observationFacts(stock),scorecard:strategyScorecard(stock)};
}
