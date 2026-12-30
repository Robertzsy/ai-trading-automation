"""Scheduler-only handoff from one read-only DSH portfolio manager to the paper engine."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from engine.config import cfg
from engine.paths import APP_ROOT, runtime_dir
from engine.server_mode import is_server_mode
from engine.trading.sessions import in_session, scheduled_slot

VERSION = "portfolio-agent-v1"
logger = logging.getLogger(__name__)


def enabled(market):
    return (market == "us" and is_server_mode() and os.getenv("ATA_PORTFOLIO_AGENT") == "1"
            and cfg.trading.get("mode") == "paper")


def is_agent(run):
    return bool(run and run.get("scheduled_slot") and run.get("market") == "us"
                and (run.get("research_policy") or {}).get("entry_policy") == VERSION)


def _read_rows(path):
    return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []


def _record_usage(key, folder):
    from engine import analysis_runs
    for index, row in enumerate(_read_rows(folder / "decision/usage.jsonl")):
        raw = row.get("usage") or {}
        usage = None
        if "inputTokens" in raw and "outputTokens" in raw:
            cached = raw.get("cacheReadTokens", 0)
            written = raw.get("cacheWriteTokens", 0)
            uncached = raw["inputTokens"] + written
            usage = dict(input_tokens=uncached + cached, output_tokens=raw["outputTokens"],
                         uncached_input_tokens=uncached, cache_read_tokens=cached, cache_write_tokens=written)
        request = dict(request_id=f"{folder.name}-{index}", model=row["model"], purpose=VERSION,
                       channel="dsh", provider="deepseek-official", stage="final_decision", label=VERSION,
                       tool_count=len(row["tools"]), max_tokens=16384, finish_reason=row.get("finish"),
                       started_at=row.get("started"), finished_at=row.get("ended"), usage=usage)
        analysis_runs.apply_event(dict(cycle_id=key, event="model_usage", request=request))


def _screening(data, plan, facts):
    held = list(data["holdings"])
    symbols = [row["symbol"] for row in plan["decisions"]]
    candidates = [s for s in symbols if s not in held]
    count = len(data["quotes"])
    return dict(market="us", generated_at=data["as_of"], source=VERSION, selection_strategy=VERSION,
                status="completed", selection_version=5, holding_symbols=held, research_symbols=symbols,
                selected_symbols=candidates, selected_count=len(candidates), quote_health=data["quote_audit"],
                discovered_count=data["quote_audit"]["requested"], candidate_count=count, prefetched_count=count,
                scored_count=0, configured_hard_pool=False, rejected=[], condition_rejected=[], conditions=[],
                candidates=[{"symbol": s} for s in facts], market_data_errors={}, reviewed_symbols=list(facts))


def _save_research(run, data, plan, facts):
    from engine import analysis_reports, analysis_runs
    key = run["cycle_id"]
    screening = _screening(data, plan, facts)
    if analysis_runs.set_selection(key, screening)["status"] != "running":
        raise InterruptedError("Research cancelled")
    analysis_runs.update(dict(cycle_id=key, stage="screening", event="checkpoint", result=screening,
                              evidence_count=len(data["quotes"])))
    analysis_runs.apply_event(dict(cycle_id=key, stage="final_decision", event="agent_end",
                                   label=VERSION, outcome="completed", summary=plan["summary"]))
    reviewed = set(screening["research_symbols"]) | set(facts)
    analysis_reports.archive_stage_results(key, {"final_decision": dict(
        plan=plan, companies=facts, as_of=data["as_of"], quote_health=data["quote_audit"],
        quotes=[q for q in data["quotes"] if q["symbol"] in reviewed])})
    analysis_runs.update(dict(cycle_id=key, stage="final_decision", event="checkpoint", result=plan,
                              evidence_count=len(data["quotes"]) + len(facts)))
    try:
        from engine.validation import record_screening
        # Held positions are a mandatory review, not new screening wins. The entire
        # validated quote table was presented for selection, without synthetic scores.
        candidates = [q for q in data["quotes"] if q["symbol"] not in data["holdings"]]
        cohort = dict(screening, research_symbols=screening["selected_symbols"],
                      scored_count=len(candidates), candidate_count=len(candidates))
        record_screening(cohort, candidates, [{"symbol": q["symbol"]} for q in candidates])
    except Exception:
        logger.exception("Could not archive agent screening cohort %s", key)
    return screening


def verify_authorization(run, snapshot, decisions, account, mandate, now):
    """A ready record or HTTP request alone can never authorize an agent order."""
    from engine.investment.mandate import round_policy
    from engine.trading.protection import execution_allowed
    if (not is_agent(run) or not enabled("us") or not snapshot or not run.get("submit")
            or run.get("catch_up") or run.get("research_study") or run["label"] == "close"
            or run["status"] != "ready_for_execution" or not execution_allowed("us")
            or not in_session("us", now) or not snapshot["in_session"]):
        raise RuntimeError("本轮无盘中自动执行授权")
    stamp = datetime.fromisoformat(snapshot["as_of"])
    if (not 0 <= (now - stamp).total_seconds() <= 300 or not in_session("us", stamp)
            or run["cycle_id"] != snapshot["cycle_id"] or snapshot["quote_audit"]["blocked"]
            or decisions != run["decisions"] or run["market"] != "us"):
        raise RuntimeError("研究快照过期或与本轮决策不匹配")
    market = cfg.market_config("us")["risk"]
    if (mandate["version"] != snapshot["version"] or mandate["profile"] != snapshot["profile"]
            or market.get("max_position_count") != snapshot["limits"][snapshot["profile"]]["max_position_count"]
            or market.get("single_sector_max_pct") != snapshot["single_sector_max_pct"]
            or mandate["version"] != run["round_mandate"]["version"]
            or any(run["research_policy"].get(k) != v for k, v in round_policy("us", cfg, mandate).items())):
        raise RuntimeError("档位或执行限额已变化")
    lots = {h["code"]: (h["shares"], h["costPrice"]) for h in account.get("holdings", [])}
    if (account["cash"] != snapshot["cash"]
            or lots != {s: (p["shares"], p["cost"]) for s, p in snapshot["holdings"].items()}):
        raise RuntimeError("本轮研究后持仓或现金发生变化")


def entry_blocks(snapshot, decisions, prices):
    """No strategy voting. Check only the evidence and price bounds for each increase."""
    missing = {}
    for row in decisions:
        if row["action"] != "BUY":
            continue
        s = row["symbol"]
        if s not in snapshot["evidence"]:
            missing[s] = "公司资料和历史行情均不可用"
        elif s not in prices or prices[s] <= row["downside_stop"]:
            missing[s] = "缺少有效报价或已跌至本轮失效价"
    return missing


def apply_exposure_limits(risk, snapshot, prices, market_config):
    """Conservative bounds on the *actual* order list. Never rely on a pending sale."""
    sectors = {row["symbol"]: row.get("sector") for row in snapshot["quotes"]}
    limits = market_config["risk"]
    held = set(snapshot["holdings"])
    exposure = {}
    for symbol, lot in snapshot["holdings"].items():
        key = sectors.get(symbol) or None
        exposure[key] = exposure.get(key, 0) + prices.get(symbol, 0) * lot["shares"]
    allowed = []
    for order in risk["orders"]:
        symbol = order["symbol"]
        if order["side"] != "BUY":
            allowed.append(order)
            continue
        sector = sectors.get(symbol)
        value = exposure.get(sector, 0) + order["shares"] * prices[symbol]
        reason = None
        if not sector:
            reason = "本股行业缺失，无法核对行业上限"
        elif symbol not in held and len(held) >= limits.get("max_position_count", 100):
            reason = "已达持仓数量上限"
        elif value + exposure.get(None, 0) > risk["equity"] * limits["single_sector_max_pct"] / 100:
            reason = "计入未分类持仓后可能超过行业上限"
        if reason:
            risk["rejected"].append(dict(symbol=symbol, order=order, reason=reason))
        else:
            allowed.append(order)
            held.add(symbol)
            exposure[sector] = value
    risk["orders"] = allowed


def _complete(run, context, folder):
    from engine import analysis_runs, scheduler
    from engine.trading.decision_execution import submit_decisions
    key = run["cycle_id"]
    data = json.loads((folder / "snapshot.json").read_text())
    plan = json.loads((folder / "plan.json").read_text())
    facts = {row["symbol"]: row for row in _read_rows(folder / "decision/facts.jsonl")}
    data["cycle_id"] = key
    data["evidence"] = [s for s, r in facts.items() if r["prices"].get("last_day") or r["financials"].get("records")]
    decisions = plan["decisions"]
    report = (folder / "analysis.md").read_text()
    warnings = list(plan["allocation"]["warnings"])
    selection = _save_research(run, data, plan, facts)
    result = dict(status="generated", label=run["label"], report_text=report, output_language=run["output_language"],
                  decisions=decisions, screening=selection, warnings=warnings, mandate=run["round_mandate"],
                  account_before={"holdings": [{"code": s} for s in data["holdings"]]})
    path = scheduler._round_report_path("us", run["label"], context["scheduled_at"])
    execution = dict(status="research_only", fills=[], rejected=[])
    if plan.get("research_only"):
        warnings.append(plan["research_only"])
    elif run["submit"] and decisions and data["in_session"] and in_session("us", scheduler._now()):
        ready = analysis_runs.update(dict(cycle_id=key, event="execution_ready", stage="final_decision",
                                          decisions=decisions, warnings=warnings, result=plan, agents_started=1))
        if ready["status"] != "ready_for_execution":
            raise InterruptedError("Research cancelled before submission")
        try:
            receipt = submit_decisions("us", decisions, label=run["label"], note=report,
                                       idempotency_key=key, requested_by=VERSION, agent_snapshot=data)
        except Exception as exc:
            logger.exception("Agent submission interrupted for %s", key)
            # Preserve an existing receipt even if a later write failed. Never retry an uncertain fill.
            from engine.portfolio.account import load
            saved = load().get("execution_receipts", {}).get(key)
            reason = f"执行异常，已停止重试。{str(exc)[:240]}"
            warnings.append(reason)
            execution = (saved if saved and saved.get("decision_fingerprint") == ready["decision_fingerprint"]
                         else dict(status="interrupted", fills=[], rejected=[{"reason": reason}]))
        else:
            execution = dict(receipt["execution"], rejected=receipt["rejected"])
            result.update(risk=receipt["risk"], audit_file=receipt["audit_file"])
    else:
        warnings.append("本轮仅保存研究，不产生订单，也不延后执行。")
    result["execution"] = execution
    if warnings:
        result["report_text"] = "\n\n".join(warnings + [report])
    analysis_runs.finish(dict(cycle_id=key, decisions=decisions, execution=execution, warnings=warnings,
                              report=str(path), audit_file=result.get("audit_file")))
    return result


def run_round(run, context, app_dir: Path, timeout):
    from engine import analysis_runs, scheduler
    from engine.dsh_bridge import _cycle_id
    from engine.research_process import run_headless
    from engine.trading.control import load_state
    key = run["cycle_id"]
    at = context["scheduled_at"]
    close = run["label"] == "close"
    slots = [cfg.close_time("us")] if close else cfg.intraday_times("us")
    state = load_state()
    if (not is_agent(run) or not enabled("us") or run["status"] != "running" or run.get("research_study")
            or context.get("catch_up") or run.get("catch_up") or state.get("paused") or state.get("kill_switch")
            or (not close and run["label"] != at.strftime("%H%M"))
            or "us" not in cfg.enabled_markets or _cycle_id("us", context) != key
            or not any(slot and scheduled_slot("us", slot, at) == at for slot in slots)
            or not 0 <= (scheduler._now() - at).total_seconds() < 3600):
        return {"status": "skipped", "reason": "agent_slot_not_eligible"}
    folder = runtime_dir() / "portfolio-agent" / key / ("retry" if run.get("automatic_retry") else "first")
    folder.mkdir(mode=0o700, parents=True)
    script = APP_ROOT / "scripts/linux/agent-review/scheduled.py"
    env = dict(os.environ, ATA_NODE_MODULES=str(app_dir / "node_modules"), PYTHONPATH=str(APP_ROOT),
               ATA_AUTONOMOUS_ROUND="1", INVESTMENT_CYCLE_ID=key)
    command = [sys.executable, "-B", str(script), str(folder), run["output_language"],
               "paper" if run["submit"] else "readonly"]
    start = time.monotonic()
    logger.info("Starting %s for %s; paper submit=%s", VERSION, key, run["submit"])
    analysis_runs.update(dict(cycle_id=key, event="stage_start", stage="screening"))
    analysis_runs.apply_event(dict(cycle_id=key, event="agent_start", stage="final_decision", label=VERSION))
    try:
        proc = run_headless(command, cycle_id=key, cwd=folder, env=env,
                            timeout=min(540, timeout, context.get("retry_timeout") or timeout))
    except InterruptedError:
        return {"status": "cancelled", "reason": "research_stopped"}
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "组合研究超时，未提交"}
    finally:
        try:
            _record_usage(key, folder)
        except Exception:
            logger.exception("Incomplete usage for %s", key)
    if proc.returncode:
        error = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        tail = (error[-1] if error else "agent exited")[:300]
        if any(s in tail.lower() for s in ("api_key", "sk-", "bearer ", "token=")):
            tail = "service credential or provider error"
        analysis_runs.apply_event(dict(cycle_id=key, event="agent_end", stage="final_decision",
                                       label=VERSION, outcome="failed", error=tail))
        return {"status": "error", "error": f"组合研究未提交。{tail}"}
    result = _complete(run, context, folder)
    result["elapsed_seconds"] = round(time.monotonic() - start, 1)
    return result
