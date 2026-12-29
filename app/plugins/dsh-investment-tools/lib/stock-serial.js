// Server-only, one symbol in flight. Checkpoint complete evidence before moving on.
import { appendFileSync, readFileSync } from "node:fs";
import { freemem } from "node:os";

export function roleLimit() {
  try {
    const available = Number(readFileSync("/proc/meminfo","utf8").match(/MemAvailable:\s+(\d+)/)[1]);
    return available < 320 * 1024 ? 1 : 2;
  } catch { return freemem() < 320 * 1024**2 ? 1 : 2; }
}

export function stageSample(stage, symbols, limit) {
  if (!process.env.ATA_MEMORY_LOG) return;
  try {
    const {rss, heapUsed, external, arrayBuffers} = process.memoryUsage();
    appendFileSync(process.env.ATA_MEMORY_LOG, JSON.stringify({at:new Date().toISOString(),stage,
      symbols,role_limit:limit,rss,heapUsed,external,arrayBuffers})+"\n",{mode:0o600});
  } catch { /* telemetry cannot stop a round */ }
}

export function boundedScript(script) {
  const rewritten = script.replace(/\bparallel\(/g, "limitedParallel(");
  return `
const limitedParallel = async tasks => {
  const out = [];
  for (let i = 0; i < tasks.length; i += args.roleLimit) {
    const part = await parallel(tasks.slice(i, i + args.roleLimit));
    out.push(...part);
  }
  return out;
};
` + rewritten;
}

export async function researchSerial({symbols, cycle, version, restore, collect, base, validate, debate, save,
                                      check, minimumTime = () => true}) {
  const state = {cycle, version, symbols, packets:{}, bases:{}, debates:{}, skipped:[], repairs:0};
  if (restore) {
    if (restore.cycle!==cycle || restore.version!==version ||
        JSON.stringify(symbols)!==JSON.stringify(restore.symbols) ||
        !restore.bases || !restore.packets || !restore.debates) throw new Error("Incompatible stock checkpoint");
    for (const symbol of symbols) {
      const saved = [restore.packets?.[symbol],restore.bases?.[symbol],restore.debates?.[symbol]];
      if (saved.some(item=>item && item.symbol!==symbol) ||
          (saved[2] && (!saved[0] || !saved[1] || saved[2].trader?.symbol!==symbol))) {
        throw new Error("Mismatched stock checkpoint");
      }
    }
    Object.assign(state, {packets:restore.packets, bases:restore.bases, debates:restore.debates,
      repairs:restore.repairs ?? 0});
  }
  for (const symbol of symbols) {
    await check();
    if (state.debates[symbol]) continue;
    if (!minimumTime()) {
      state.skipped.push(symbol);
      await save(state);
      continue;
    }
    stageSample("data_preparation",1,roleLimit());
    if (!state.packets[symbol]) {
      const packet = await collect(symbol);
      if (packet?.symbol !== symbol) throw new Error("Invalid packet for " + symbol);
      state.packets[symbol] = packet;
      await save(state);
    }
    const packet = state.packets[symbol];
    let record = state.bases[symbol];
    if (!record || (restore && !validate(record,symbol).analyses.length)) {
      record = await base(symbol,packet);
      if (!record || record.symbol !== symbol) record = {symbol,analyses:[]};
      state.bases[symbol] = record;
      await save(state);
    }
    let row = validate(record, symbol);
    if (row.analyses.length && row.missing_roles.length && state.repairs < 2 &&
        minimumTime() && !record.repaired) {
      state.repairs++;
      record.repaired = true;
      await save(state);
      const repair = await base(symbol,packet,[row.missing_roles[0]]);
      if (repair?.symbol === symbol) {
        record.analyses.push(...(repair.analyses ?? []).filter(x=>x?.role===row.missing_roles[0]));
        row = validate(record, symbol);
        await save(state);
      }
    }
    if (!row.analyses.length) continue;
    const opinion = await debate(row,packet);
    if (opinion?.symbol===symbol && opinion.trader?.symbol===symbol) {
      state.debates[symbol] = opinion;
      await save(state);
    }
  }
  return state;
}
