"""Per-round analysis reports (the missing third leg of the report pipeline).

Why this module exists
----------------------
``_write_report`` in ``engine.scheduler`` is reachable from exactly three call
sites, and **none of them runs for a web-launched analysis round**:

* ``scheduler._run_intraday_job`` / ``_run_close_job`` — scheduled rounds only.
* ``trading.decision_execution.submit_decisions`` — the trading path.

Web analysis rounds force ``submit=False`` (``engine/api/server.py``), never
call ``submit_decisions``, and stop at ``ready_for_execution``.  So they
generated no report, stored no report, had no query endpoint and nothing to
display.  This module supplies the missing generator.

Two outputs per round
---------------------
1. **Round report** — ``runtime/reports/{YYYYMMDD}-{market}-{label}-{cycle_id}.md``
   Human-readable, one file per round. The ``{cycle_id}`` suffix is what makes
   per-round reports addressable; the pre-existing
   ``{YYYYMMDD}-{market}-{label}.md`` pattern is untouched so every existing
   glob/reader keeps working.
2. **Full archive** — ``runtime/analysis_runs/archive/{cycle_id}/{stage}.json``
   The workflow truncates stage results to 1600 chars (``compact()`` in
   ``analysis-workflow.js``) before checkpointing, so the durable checkpoint is
   lossy. When a caller supplies an untruncated ``archive`` payload we persist
   it verbatim for forensics, and the round report links to it.

Report generation must never fail a round: it is an auxiliary record, the same
posture ``decision_execution`` takes for its own report/notify step.
"""
from __future__ import annotations
from engine.localization import message, current_language, render_in_run_language

import json
import html
import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from engine.atomic_write import write_text_atomic

logger = logging.getLogger("ai-trading-automation.analysis-reports")

MAX_LOG_TAIL = 50
MAX_SUMMARY_CHARS = 400


def _reports_dir() -> Path:
    from engine.paths import runtime_dir

    return runtime_dir() / "reports"


def _analysis_dir() -> Path:
    from engine.paths import runtime_dir

    return runtime_dir() / "analysis_runs"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe(value: Any, limit: int = 200) -> str:
    """Single-line, table-safe text."""
    text = str(value if value is not None else "").strip()
    text = text.replace("|", "/").replace("\r", " ").replace("\n", " ")
    return text[:limit]


def _fmt_duration(ms: Any) -> str:
    if not isinstance(ms, int) or isinstance(ms, bool) or ms < 0:
        return "-"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}{message('report.s')}"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}{message('report.min.2')}{remainder}{message('report.s')}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}{message('report.h')}{minutes}{message('report.min')}"


def round_report_path(run: Mapping[str, Any]) -> Path:
    """Per-round report path: ``{YYYYMMDD}-{market}-{label}-{cycle_id}.md``."""
    cycle_id = _safe(run.get("cycle_id"), 120)
    market = _safe(run.get("market"), 12).lower() or "cn"
    label = _safe(run.get("label"), 40) or "analysis"
    stamp = _safe(run.get("started_at"), 40)
    try:
        day = datetime.fromisoformat(stamp).strftime("%Y%m%d")
    except (TypeError, ValueError):
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
    safe_label = "".join(char if (char.isalnum() or char in "._-") else "-" for char in label) or "analysis"
    safe_cycle = "".join(char if (char.isalnum() or char in "._-") else "-" for char in cycle_id)
    return _reports_dir() / f"{day}-{market}-{safe_label}-{safe_cycle}.md"


def _slug(value: Any, limit: int = 120) -> str:
    """Filesystem-safe token derived from an untrusted identifier.

    `cycle_id` arrives over HTTP, so it must never be able to escape the
    archive directory. Everything outside ``[A-Za-z0-9._-]`` becomes ``-``,
    which also neutralises path separators, ``..`` traversal and drive letters.
    """
    text = "".join(
        char if (char.isalnum() or char in "._-") else "-" for char in str(value or "")
    ).strip("-")
    return text[:limit] or "unknown"


def archive_stage_results(cycle_id: str, results: Mapping[str, Any]) -> Optional[str]:
    """Persist untruncated stage results; return the archive directory path.

    Returns ``None`` when there is nothing to archive. Never raises.
    """
    if not results:
        return None
    try:
        directory = _analysis_dir() / "archive" / _slug(cycle_id)
        directory.mkdir(parents=True, exist_ok=True)
        for stage, payload in results.items():
            target = directory / f"{_slug(stage, 80)}.json"
            write_text_atomic(target, json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return str(directory)
    except Exception:  # noqa: BLE001 - the archive is auxiliary
        logger.exception("[ANALYSIS-REPORT:%s] archive write failed", cycle_id)
        return None


def read_archived_stage(cycle_id: str, stage: str) -> Any:
    """Read a named research stage, without accepting filesystem paths."""
    from engine.analysis_runs import _cycle_id

    cycle_id = _cycle_id(cycle_id)
    if stage not in {"stock_progress", "shared_research", "research_briefs", "base_research", "research_debate", "portfolio_draft", "risk_review", "final_decision"}:
        raise ValueError("unknown research archive stage")
    target = _analysis_dir() / "archive" / _slug(cycle_id) / f"{stage}.json"
    try:
        directory = target.parent
        # Prefer the atomic stage commit, including after a crash before the
        # legacy report archive/progress projection was written.
        commits = [directory / f"{stage}.checkpoint.json"]
        if stage == "research_briefs":
            commits = sorted(directory.glob("*.checkpoint.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        for commit in commits:
            if commit.exists():
                record = json.loads(commit.read_text(encoding="utf-8"))
                if stage in record.get("archives", {}):
                    return record["archives"][stage]
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _goal_section(goal: Optional[Mapping[str, Any]], history_row: Optional[Mapping[str, Any]], number: int) -> List[str]:
    """Render the objective-completion section (empty when no goal is attached)."""
    if not goal and not history_row:
        return []
    lines = [f"## {_cn(number)}{message('report.round.goals.and.progress')}", ""]
    if goal:
        lines.append(f"{message('report.overall.goal')}{_safe(goal.get('title'), 200) or message('report.untitled')}")
        lines.append(f"{message('report.goal.status')}{_safe(goal.get('status'), 40) or 'active'}")
        if goal.get("horizon"):
            horizon = goal.get("horizon") or {}
            if horizon.get("until"):
                lines.append(f"{message('report.deadline')}{_safe(horizon.get('until'), 40)}")
    if not history_row:
        lines.append(message('report.this.round.has.not.yet.been.evaluated.goal.evaluation.is.recorded.asynchron'))
        lines.append("")
        return lines
    score = history_row.get("weighted_score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        lines.append(f"{message('report.weighted.progress')}{float(score):.0%}")
    lines.extend(["", message('report.sub.goal.priority.metric.target.actual.met'), "|---|---|---|---|---|---|"])
    sub_goals = {
        str(item.get("id")): item
        for item in (goal.get("sub_goals") if isinstance(goal, Mapping) else []) or []
        if isinstance(item, Mapping)
    }
    per = history_row.get("per_sub_goal") or {}
    if isinstance(per, Mapping) and per:
        for sub_id, result in per.items():
            definition = sub_goals.get(str(sub_id), {})
            metric = definition.get("metric") or {}
            met = bool((result or {}).get("met")) if isinstance(result, Mapping) else False
            actual = (result or {}).get("actual") if isinstance(result, Mapping) else None
            lines.append(
                f"| {_safe(definition.get('title') or sub_id, 60)} | {_safe(definition.get('priority'), 8) or '-'} | {_safe(metric.get('name'), 40) or '-'} | {_safe(metric.get('op'), 4)}{_safe(metric.get('target'), 20)} | {(_safe(actual, 20) if actual is not None else message('report.unavailable'))} | {(message('report.yes') if met else message('report.no'))} |"
            )
    else:
        lines.append("| - | - | - | - | - | - |")
    deviation = history_row.get("deviation")
    if isinstance(deviation, list) and deviation:
        lines.extend(["", message('report.deviations')])
        lines.extend(f"- {_safe(item, 200)}" for item in deviation[:10])
    focus = history_row.get("next_focus")
    if isinstance(focus, list) and focus:
        lines.extend(["", message('report.next.round.focus')])
        lines.extend(f"- {_safe(item, 200)}" for item in focus[:10])
    lines.append("")
    return lines


def _cn(number: int) -> str:
    if current_language() == "en":
        return str(number)
    """1 -> 一, 2 -> 二 … (report section numbering)."""
    digits = "零一二三四五六七八九"
    if number <= 0:
        return "零"
    if number < 10:
        return digits[number]
    if number == 10:
        return "十"
    if number < 20:
        return "十" + digits[number - 10]
    tens, ones = divmod(number, 10)
    return digits[tens] + "十" + (digits[ones] if ones else "")


def _stage_section(run: Mapping[str, Any], number: int) -> List[str]:
    stages = run.get("stages") or {}
    if not isinstance(stages, Mapping) or not stages:
        return []
    order = [
        "preparing", "resuming", "base_research", "research_debate",
        "portfolio_draft", "risk_review", "final_decision", "execution",
    ]
    labels = {
        "preparing": message('report.preparing.data'), "resuming": message('report.restoring.checkpoints'),
        "base_research": message('report.four.base.research.roles'), "research_debate": message('report.bull.bear.debate.and.research.review'),
        "portfolio_draft": message('report.portfolio.draft'), "risk_review": message('report.risk.debate.and.review'),
        "final_decision": message('report.final.portfolio.decision'), "execution": message('report.hard.risk.checks.and.paper.execution'),
        "ready_for_execution": message('report.awaiting.approval'), "completed": message('report.completed'),
        "failed": message('report.failed'), "cancelled": message('report.stopped'),
    }
    status_labels = {
        "completed": message('report.completed'), "running": message('report.running'), "failed": message('report.failed'),
        "cancelled": message('report.stopped'), "pending": message('report.waiting'),
    }
    known = [name for name in order if name in stages]
    extra = [name for name in stages if name not in order]
    lines = [f"## {_cn(number)}{message('report.stage.timeline')}", "", message('report.stage.status.started.ended.duration.tasks'), "|---|---|---|---|---|---|"]
    for name in [*known, *extra]:
        state = stages.get(name) or {}
        if not isinstance(state, Mapping):
            continue
        total = state.get("agents_total")
        done = state.get("agents_done")
        failed = state.get("agents_failed")
        subtasks = f"{done or 0}/{total or 0}"
        if failed:
            subtasks += f"{message('report.failed.2')}{failed}）"
        lines.append(
            f"| {_safe(labels.get(name, name), 40)} "
            f"| {_safe(status_labels.get(str(state.get('status')), state.get('status')), 20)} "
            f"| {_safe(str(state.get('started_at') or '-')[11:19], 12) or '-'} "
            f"| {_safe(str(state.get('finished_at') or '-')[11:19], 12) or '-'} "
            f"| {_fmt_duration(state.get('duration_ms'))} "
            f"| {subtasks} |"
        )
    lines.append("")
    return lines


def _agent_section(run: Mapping[str, Any], number: int = 3) -> List[str]:
    agents = run.get("agents") or {}
    if not isinstance(agents, Mapping) or not agents:
        return []
    lines = [
        f"## {_cn(number)}{message('report.task.details')}", "",
        message('report.task.stage.status.duration.result.summary'), "|---|---|---|---|---|",
    ]
    rows = sorted(
        (value for value in agents.values() if isinstance(value, Mapping)),
        key=lambda item: (str(item.get("started_at") or ""), str(item.get("label") or "")),
    )
    for agent in rows:
        status = str(agent.get("status"))
        status_text = {"completed": message('report.completed.3'), "running": message('report.running'), "failed": message('report.failed'), "cancelled": message('report.stopped')}.get(
            status, status or "-"
        )
        summary = agent.get("summary") or agent.get("error") or "-"
        lines.append(
            f"| {_safe(agent.get('label') or '-', 80)} "
            f"| {_safe(agent.get('phase') or agent.get('stage') or '-', 40)} "
            f"| {status_text} "
            f"| {_fmt_duration(agent.get('duration_ms'))} "
            f"| {_safe(summary, MAX_SUMMARY_CHARS)} |"
        )
    lines.append("")
    return lines


def _blocker_labels():
    names = {"missing_coverage":"基础缺项", "missing_debate":"辩论缺项", "pending_condition":"待确认",
             "above_ceiling":"超过买入上限", "below_stop":"触及失效价", "quote_missing":"报价缺失",
             "missing_or_duplicate_vote":"缺票或重复", "no_buy_votes":"无买入票", "veto":"明确否决",
             "low_confidence":"置信度不足", "invalid_weight":"仓位无效", "risk_not_approved":"风险未批准",
             "insufficient_votes":"票数不足", "non_executable":"仅供参考或强制分配", "conditional_buy":"附条件买入",
             "no_plan":"无可核实方案", "plan_mismatch":"方案不一致", "nonpositive_forecast":"预期收益非正或无效",
             "unverified_evidence":"证据未核实", "invalid_reward_risk":"价格或收益风险比不合格",
             "incomplete_plan":"缺价格计划", "invalid_ballot":"意见未通过", "event_date":"日期矛盾",
             "breakout_unconfirmed":"收盘或量能未确认", "net_reward_risk":"计入滑点后不足 1.5 倍",
             "not_ready":"等待确认","not_executable":"现价不可执行","risk_permission":"风控许可或额度不合格",
             "portfolio_limits":"组合额度不足或已持仓","opportunity_score":"未满足正常或试探档要求","missing_evidence":"证据缺失",
             "evidence_quality":"证据质量不足","unverified_stop":"止损距离不合格","invalid_trigger":"触发价不合格"}
    for role, title in (("trader","交易员"),("draft","组合"),("risk","风控"),("final","最终经理")):
        for suffix, text in (("pending","待确认"),("blocked","整股受限"),("veto","否决"),
                             ("not_ready","未确认"),("limits","额度不合格"),("invalid","票据无效")):
            names[role+"_"+suffix]=title+text
    return names


def _study_section(run, english):
    if not run.get("close_trial") and not (run.get("research_policy") or {}).get("plan_version"):
        return []
    from engine.research_evaluation import _phase
    from engine.research_trial import ARMS
    from engine.paths import runtime_dir
    base = {row["symbol"]:row.get("analyses",[]) for row in _phase(run,"base_research",[])}
    decisions = {row["symbol"]:row for row in run.get("decisions") or []}
    labels = {} if english else _blocker_labels()
    lines = ["### " + ("Direction and entry alternatives" if english else "方向和入场方案"), ""]
    for symbol, decision in decisions.items():
        if decision.get("screening"):
            label = "Skipped before model review" if english else "初筛未通过，未调用研究模型"
            lines.append(f"- **{_safe(symbol)}** · {label} · {_safe(decision['screening'].get('reason'))}")
    for row in _phase(run,"research_debate",[]):
        s = row.get("symbol")
        manager, trader = row.get("manager") or {}, row.get("trader") or {}
        decision = decisions.get(s,{})
        entry = (decision.get("entry_review") or {}).get("price")
        if "plans" in row:
            label = "No qualified hypothesis" if english else "没有可核实的候选方案"
            verdict = _safe(manager.get("verdict"), 380)
            lines.append(f"**{_safe(s)}** · {_safe(decision.get('action'))} · {verdict or label}")
            facts = decision.get("fact_check") or {}
            if facts.get("averages"):
                comparisons = []
                for name, record in facts["averages"].items():
                    op = {"below":"<", "above":">", "equal":"="}.get(record.get("relation"), "?")
                    comparisons.append(f"{_safe(facts['price'])} {op} {_safe(name.upper())} {_safe(record.get('price'))}")
                lines.append("- " + ("Price check" if english else "程序核算现价") + " · " + " / ".join(comparisons))
            if facts.get("conflicts"):
                text = "Contradictory comparisons, see calculated values above" if english else "以下文字与行情冲突，价格关系以程序核算为准"
                lines.append("- " + text + " · " + _safe(", ".join(facts["conflicts"])))
            if facts.get("excluded"):
                lines.append("- " + ("Conflicting fields excluded" if english else "已排除冲突数据") + " · " + _safe(", ".join(facts["excluded"])))
            news = facts.get("news")
            if news:
                text = "News · dated / total · full texts verified" if english else "新闻 · 有日期 / 总条数 · 已核实全文"
                lines.append(f"- {text} · {news.get('dated','—')}/{news.get('total','—')} · {news.get('verified','—')}")
            financials = facts.get("financials")
            if financials:
                text = "Disclosed reports" if english else "已披露财报"
                flags = ["Fallback source" if english else "备用数据源"] if financials.get("degraded") else []
                flags.extend(_safe(gap) for gap in financials.get("gaps") or [])
                lines.append(" · ".join([f"- {text} {_safe(financials.get('reports'))}", *flags]))
            if not row["plans"]:
                lines.append(label)
            checks = {p["plan_id"]:p for p in decision.get("plan_reviews", [])}
            for p in row["plans"]:
                key = p["plan_id"]
                count = (checks.get(key, {}).get("consensus") or {}).get("votes", "—")
                title = key if english else {"repair":"短线修复","trend":"趋势反转"}.get(key,key)
                target, stop, net, cap = (_safe(p.get(k)) or "—" for k in
                                          ("upside_target","downside_stop","net_reward_risk","fill_ceiling"))
                if p.get("needs_new_plan"):
                    cap = "—"
                details = (f"Target {target} · Stop {stop} · Net R {net} · Theoretical fill ceiling {cap}" if english else
                           f"目标 {target} · 失效位 {stop} · 净收益风险比 {net} · 理论成交上限 {cap}")
                if decision.get("action")=="BUY" and decision.get("plan_id")==key and not p.get("needs_new_plan"):
                    verified = _safe(decision.get("max_buy_price")) or "—"
                    details += (" · Reviewed fill limit " if english else " · 复核后最高成交价 ") + verified
                lines.append(f"- **{_safe(title)}** · {count}/4 · {details}")
                card = checks.get(key, {})
                conflict = card.get("recheck_conflict")
                if isinstance(conflict, Mapping) and card.get("needs_new_plan"):
                    detail = "Required level exceeds quote ceiling" if english else "必要确认价超过报价上限"
                    lines.append(f"  - {detail} · {_safe(conflict.get('ref'))} {_safe(conflict.get('price'))} > {_safe(conflict.get('net_ceiling'))}")
                if card.get("opportunity_score") is not None:
                    consensus = card.get("consensus") or {}
                    fields = ("Opportunity","Evidence","Risk permission","Blockers") if english else (
                        "机会分","证据质量","风控许可","拦截原因")
                    quality = card.get("evidence_quality")
                    permission = consensus.get("permission") or "—"
                    if not english:
                        permission = {"allow_normal":"允许正常仓位","allow_probe":"仅允许试探",
                                      "pending":"待确认","deny":"否决","missing":"缺失"}.get(permission, permission)
                    reasons = (labels.get(code,code) for code in consensus.get("blockers") or [])
                    values = [card["opportunity_score"],f"{quality:.0%}" if type(quality) in (int,float) else "—",
                              permission, ", ".join(reasons) or "—"]
                    lines.append("  - " + " · ".join(f"{k} {_safe(v)}" for k,v in zip(fields,values)))
                    if consensus.get("probe_min") is not None:
                        text = "Score thresholds for probe / normal" if english else "试探 / 正常仓位分数门槛"
                        lines.append(f"  - {text} · {_safe(consensus['probe_min'])} / {_safe(consensus.get('normal_min'))}")
                    if consensus.get("sizing") and decision.get("plan_id")==key:
                        size = consensus["sizing"]
                        label = size if english else {"normal":"正常仓位","probe":"小仓试探","blocked":"未放行"}.get(size,size)
                        weight = decision.get("target_weight")
                        pct = f"{weight:.2%}" if type(weight) in (int,float) else "—"
                        lines.append("  - " + ("Decision" if english else "程序裁决") + " · " + _safe(label) + " · " + pct)
                for key in ("target_basis","stop_basis","prerequisite"):
                    if p.get(key):
                        lines.append("  - " + _safe(p[key], 260))
                if p.get("watch_trigger"):
                    text = "Review only" if english else "到价复核"
                    note = ""
                    if p.get("needs_new_plan"):
                        note = " · Rebuild plan, no executable price" if english else " · 原方案不可执行，仅提醒重新研究"
                        if p.get("net_ceiling") is not None:
                            note += (" · Previous quote ceiling " if english else " · 原最高报价 ") + _safe(p["net_ceiling"])
                    expiry = p.get("watch_expiry_days")
                    direction = p.get("watch_direction")
                    if not english:
                        direction = {"above":"向上","below":"向下"}.get(direction,"")
                    term = (f"{expiry} sessions" if english else f"{expiry} 个交易日") if expiry else "—"
                    lines.append(f"  - {text} {_safe(p['watch_trigger'])} · {_safe(direction)} · {_safe(term)} · R {_safe(p.get('trigger_net_reward_risk')) or '—'}{note}")
            lines.append("")
            continue
        cap,stop,target = (trader.get(k) for k in ("max_buy_price","downside_stop","upside_target"))
        def ratio(price):
            if all(type(n) in (int,float) for n in (target,price,stop)) and 0<stop<price<target:
                return f"{(target-price)/(price-stop):.2f}"
            return "—"
        good = sum(a.get("stance")=="bullish" for a in base.get(s,[]))
        direction = _safe(manager.get("direction")) or "—"
        if english:
            lines.append(f"**{_safe(s)}** · Bullish base views {good}/4 · Direction {direction} · Trader {_safe(trader.get('action'))}")
            lines.append(f"- Snapshot {_safe(entry) or '—'} · Reward/risk {ratio(entry)} · Limit {_safe(cap) or '—'} · Reward/risk {ratio(cap)}")
        else:
            direction = {"bullish":"偏多","bearish":"偏空","neutral":"中性"}.get(direction,"未分列")
            lines.append(f"**{_safe(s)}** · 基础看多 {good}/4 · 方向 {direction} · 交易员 {_safe(trader.get('action'))}")
            lines.append(f"- 快照价 {_safe(entry) or '—'} · 毛收益风险比 {ratio(entry)} · 入场上限 {_safe(cap) or '—'} · 上限处毛收益风险比 {ratio(cap)}")
        for key,label in (("normal","正常参与"),("probe","试探"),("wait","等待"),("pass","放弃")):
            text = (trader.get("alternatives") or {}).get(key)
            if text:
                lines.append(f"- **{key if english else label}**　{_safe(text,320)}")
        lines.append("")
    if not run.get("close_trial"):
        return lines
    try:
        import json
        summary = json.loads((runtime_dir()/"validation"/"close-study.json").read_text(encoding="utf-8"))
        if summary["first_day"] == run["close_trial"]["start"]:
            lines.append("### " + ("Previous validation" if english else "上次验证进度") + " · " + summary["as_of"][:10])
            for arm in ARMS:
                stats = summary["arms"][arm]
                label = "completed rounds / mature 20-day samples" if english else "已完成轮次 / 已到期且有报价的 20 日样本"
                lines.append(f"- {arm} · {label}　{stats['completed']} / {stats['horizons']['20']['observed']}")
                outcome = summary["price_paths"][arm]["20"]
                if outcome["observed"] and outcome.get("wait_minus_now") is not None:
                    title = "Wait vs immediate, price only" if english else "按价等待相对立即参与的差额，仅比较报价"
                    lines.append(f"  - {title}　{outcome['wait_minus_now']:+.2%} · n={outcome.get('comparable',outcome['observed'])}")
            for version, stats in summary.get("protocols", {}).items():
                checks = stats.get("plan_checks", {})
                if "complete_ballots" not in checks:
                    continue
                label = "Complete ballots / plans" if english else "四层表决完整的方案数 / 方案总数"
                usage = "Tokens per symbol" if english else "每股平均 token"
                unit = f"{stats['unit']:,.0f}" if stats.get("unit") else "—"
                lines.append(f"- {_safe(version)} · {label} {checks['complete_ballots']}/{checks['assessed']} · {usage} {unit}")
                for horizon, groups in stats.get("calibration", {}).items():
                    group = groups.get("all", {})
                    if not group.get("observed"):
                        continue
                    label = "Sessions · immediate / cash / price-only wait minus immediate" if english else "交易日 · 立即参与 / 放弃 / 仅按价格等待相对立即参与"
                    delta = group.get("price_only_delta")
                    diff = f"{delta:+.2%}" if delta is not None else "—"
                    lines.append(f"  - {horizon} {label}　{group['immediate']:+.2%} / 0% / {diff} "
                                 f"· n={group['observed']} · {'paired' if english else '可配对'}={group['price_only_n']}")
            ranking = summary["ranking"]["20"]["opportunity-v1"]
            if ranking["matched_rounds"]:
                title = "New vs original ranking" if english else "新排名相对原排名的 20 日表现"
                lines.append(f"- {title}　{ranking['minus_v4']:+.2%} · n={ranking['matched_rounds']}")
            books = summary["cumulative_books"].get("comparison") or {}
            if books.get("comparable"):
                title = "Three or four vs four votes, simulated equity" if english else "三票试探加四票相对仅四票的对照净值差"
                lines.append(f"- {title}　USD {books['equity_difference']:+,.2f}")
            if not summary["enough_for_first_review"]:
                lines.append("Insufficient data for an economic conclusion." if english else "样本或运行条件尚不足以判断改版效果。")
            lines.append("")
    except (OSError,ValueError,KeyError,TypeError):
        pass
    return lines


def _price_scenarios(row, english):
    """Report computed scenarios after the vote. Never treat them as forecasts or fills."""
    review = row.get("entry_review") or {}
    scenario = review.get("stop_scenario")
    if not isinstance(scenario, Mapping) or row.get("action") not in ("BUY", "WATCH"):
        return []
    def number(key):
        value = scenario.get(key)
        return type(value) in (int, float) and math.isfinite(value) and value > 0

    if not all(number(k) for k in ("quote", "stop", "net_loss_pct", "net_gain_pct")):
        return []
    if (scenario["quote"] != review.get("price") or scenario["stop"] != row.get("downside_stop")
            or not number("target") or scenario["target"] != row.get("upside_target")):
        return []
    label = "Price scenarios with slippage, not forecasts" if english else "价格情景（含双边滑点，不代表预测）"
    text = (f"- {_safe(row['symbol'])} · {label} · "
            f"{scenario['quote']:g} → {scenario['stop']:g} (−{scenario['net_loss_pct']:.2f}%)"
            f" / {scenario['quote']:g} → {_safe(row.get('upside_target'))} (+{scenario['net_gain_pct']:.2f}%)")
    if (row["action"] == "BUY" and number("weight") and scenario["weight"] == row.get("target_weight")
            and number("net_account_loss_pct")):
        label = "Account loss at stop, target weight" if english else "按目标仓位估算触及止损时的账户损失"
        text += f" · {label} {scenario['weight']:.2%} × {scenario['net_loss_pct']:.4f}% ≈ {scenario['net_account_loss_pct']:.4f}%"
    return [text]


def _strategy_scores(rows, english):
    scored = [(row.get("symbol"), row["buy_consensus"].get("scorecard")) for row in rows]
    scored = [(symbol, card) for symbol, card in scored if isinstance(card, Mapping)]
    if not scored:
        return []
    labels = {"bullish": "偏多", "neutral": "中性", "bearish": "偏空", "unknown": "未知"}
    keys = ("growth", "earnings_quality", "valuation", "trend", "volume_price", "events")
    lines = [
        "### Research scores (0–10)" if english else "### 研究评分（0–10 分）", "",
        ("Mean of at least three available dimensions. Below 4.5 is bearish, above 5.5 bullish. "
         "Sentiment is separate. A dash indicates missing data. Scores are not probabilities."
         if english else "六项中至少三项有依据时计算等权均分。低于 4.5 偏空，高于 5.5 偏多，其余为中性。"
         "情绪单列，缺项显示为 —。分数不代表胜率。"), "",
        ("| Symbol | Growth | Earnings quality | Valuation | Trend | Price & volume | Events | Coverage | Mean | Bias | Sentiment |"
         if english else "| 标的 | 增长 | 盈利质量 | 估值 | 趋势 | 量价 | 事件 | 覆盖 | 均分 | 方向 | 情绪 |"),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for symbol, card in scored:
        scores = card["scores"] if isinstance(card.get("scores"), Mapping) else {}
        direction = card.get("stance", "unknown")
        mean = card.get("overall_score")
        values = [_safe(scores.get(k)) or "—" for k in keys]
        values.extend([f"{_safe(card.get('coverage'))}/6", f"{mean:.2f}" if isinstance(mean, (int, float)) else "—",
                       _safe(direction if english else labels.get(direction, "未知")), _safe(card.get("sentiment")) or "—"])
        lines.append("| " + " | ".join([_safe(symbol), *values]) + " |")
    return lines + [""]


def ballot_section(run):
    """Describe the proposal separately from approved size and actual fills."""
    english = current_language() == "en"
    policy = run.get("research_policy") or {}
    rows = [d for d in run.get("decisions") or [] if isinstance(d, Mapping) and d.get("buy_consensus")]
    if not rows and not policy:
        return []
    lines = ["## " + ("Entry review" if english else "入场复核"), ""]
    if run.get("research_study"):
        lines.extend(["**Read-only study. Orders disabled.**" if english else "**对照研究，禁止提交订单。**", ""])
        if (run.get("research_policy") or {}).get("plan_version"):
            from engine.research_trial import protocol
            lines.extend([_safe(protocol(run)), ""])
        lines.extend(_study_section(run,english))
    if policy:
        preset, actual = policy["preset"], policy["limits"]
        protocol = run.get("research_study") or policy.get("entry_policy") or policy["version"]
        lines.extend([f"{_safe(policy['profile'])} · {_safe(policy['source'])} · {_safe(protocol)}", "",
                      "| Limit | Preset | Effective |" if english else "| 限制 | 预设 | 本轮生效 |", "|---|---:|---:|"])
        for k, name in (("max_order_value_pct", "单笔上限 %"), ("max_position_pct", "单股上限 %"),
                        ("max_total_position_pct", "总仓上限 %"), ("single_stock_max_pct", "市场单股上限 %"), ("min_confidence", "执行最低置信度"),
                        ("min_cash_reserve_pct", "现金下限 %")):
            lines.append(f"| {k if english else name} | {_safe(preset.get(k)) or '—'} | {_safe(actual.get(k)) or '—'} |")
        lines.append("")
    screen = (((run.get("checkpoints") or {}).get("screening") or {}).get("result") or {})
    health = screen.get("quote_health") or {}
    if health:
        label = "Validated quotes / snapshots" if english else "行情校验通过数 / 预取复核通过数"
        lines.extend([f"{label} · {health.get('valid')}/{health.get('requested')} · "
                      f"{health.get('snapshot_valid')}/{health.get('snapshot_requested')} · {_safe(screen.get('status'))}", ""])
    for d in run.get("decisions") or []:
        h = d.get("holding_review") or {}
        if h.get("disposition"):
            name = h["disposition"]
            text = name if english else {"reduce":"减仓","hold":"保留","exit":"清仓"}.get(name,name)
            lines.append(f"- {_safe(d.get('symbol'))} · {_safe(text)} · {_safe(d.get('reason'))}")
    if not rows:
        return lines
    lines.extend(_strategy_scores(rows, english))
    intents = any(row["buy_consensus"].get("intents") for row in rows)
    if intents:
        lines.extend(["### Model opinions and program decision" if english else "### 模型意见与程序决定", "",
                      ("A probe halves the baseline once. Deferring permits quant entry. A wait or veto blocks this symbol."
                       if english else "试探按基准仓位减半一次。交由量化表示允许程序独立判断。等待或否决会阻止本股本轮入场。"), ""])
    column = ("Program" if english else "程序决定") if intents else ("BUY" if english else "买入票")
    lines.extend([f"| Symbol | Trader / Draft / Risk / Final | {column} | Research weight | Blockers |" if english else
                  f"| 标的 | 交易员 / 组合 / 风险 / 最终 | {column} | 复核目标仓位 | 阻挡原因（首项在前） |",
                  "|---|---|---:|---:|---|"])
    names = _blocker_labels()
    intent_labels = {"normal":"正常买入", "probe":"试探", "reserve":"交由量化", "wait":"等待", "veto":"否决"}
    for row in rows:
        c = row["buy_consensus"]
        votes = f"{c['votes']}/4" if c.get("votes") is not None else "—"
        decision = _safe(row.get("action")) if intents else votes
        opinions = []
        for key in ("trader","draft","risk","final"):
            intent = (c.get("intents") or {}).get(key)
            value = (intent if english else intent_labels.get(intent)) or c.get("actions", {}).get(key)
            opinions.append(_safe(value) or "—")
        actions = " / ".join(opinions)
        reasons = ", ".join(_safe(k if english else names.get(k,k)) for k in c.get("blockers", []))
        weight = f"{row['target_weight']:.2%}" if row.get("action") == "BUY" else "—"
        symbol = _safe(row["symbol"])
        if row.get("plan_id"):
            symbol += " · " + _safe(row["plan_id"])
        lines.append(f"| {symbol} | {actions} | {decision} | {weight} | {reasons or '—'} |")
    details = []
    for row in rows:
        review = row.get("entry_review") or {}
        if review.get("net_ceiling") is not None:
            label = "Net R / price ceiling at 1.5R" if english else "现价净收益风险比 / 1.5 倍对应最高参考价"
            details.append(f"- {_safe(row['symbol'])} · {label} · {_safe(review.get('net_reward_risk')) or '—'} / "
                           f"{_safe(review.get('net_ceiling'))}")
        details.extend(_price_scenarios(row, english))
    return lines + [""] + details + ([""] if details else [])


def _decision_section(run: Mapping[str, Any], number: int = 4) -> List[str]:
    decisions = run.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        return []
    action_labels = {"BUY": message('report.buy.increase'), "SELL": message('report.sell.reduce'), "HOLD": message('report.hold.wait')}
    lines = [
        f"## {_cn(number)}{message('report.research.conclusions.by.security')}", "",
        message('report.security.recommendation.target.weight.confidence.rationale.evidence'),
        "|---|---|---|---|---|---|",
    ]
    for item in decisions:
        if not isinstance(item, Mapping):
            continue
        weight = item.get("target_weight")
        confidence = item.get("confidence")
        weight_text = f"{float(weight):.0%}" if isinstance(weight, (int, float)) and not isinstance(weight, bool) else "-"
        confidence_text = (
            f"{float(confidence):.0%}" if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else "-"
        )
        evidence = item.get("evidence_ids")
        evidence_text = (f"{len(evidence)}{message('report.items.2')} — " + _safe(", ".join(str(value) for value in evidence), 500)) if isinstance(evidence, list) else "-"
        lines.append(
            f"| {_safe(item.get('symbol'), 20)} "
            f"| {_safe(message('report.watch.zero.weight') if str(item.get('action')).upper() == 'BUY' and isinstance(weight, (int, float)) and weight <= 0 else action_labels.get(str(item.get('action', '')).upper(), item.get('action')), 40)} "
            f"| {weight_text} | {confidence_text} "
            f"| {_safe(item.get('reason'), 240)} | {evidence_text} |"
        )
    lines.append("")
    return lines


def _iso_dt(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _summary_section(run: Mapping[str, Any]) -> List[str]:
    """Decision summary first: what the round concluded, at a glance.

    Mirrors TradingAgents' portfolio-manager decision block: the reader sees
    the recommendation, rating, confidence and weight before any narrative.
    """
    decisions = [item for item in (run.get("decisions") or []) if isinstance(item, Mapping)]
    if not decisions:
        return []
    counts = {"BUY": 0, "SELL": 0, "HOLD": 0}
    confidences: List[float] = []
    for item in decisions:
        action = str(item.get("action") or "").upper()
        counts[action] = counts.get(action, 0) + 1
        value = item.get("confidence")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            confidences.append(float(value))
    average = f"{sum(confidences) / len(confidences):.0%}" if confidences else "-"
    lines = [
        message('report.1.decision.summary'),
        "",
        f"{message('report.securities.researched')}{len(run.get('symbols') or [])}{message('report.buy')}{counts.get('BUY', 0)}{message('report.sell')}{counts.get('SELL', 0)}{message('report.hold')}{counts.get('HOLD', 0)}{message('report.average.confidence')}{average}",
        "",
        message('report.security.rating.confidence.target.weight.conclusion'),
        "|---|---|---|---|---|",
    ]
    for item in decisions:
        action = str(item.get("action") or "").upper()
        weight = item.get("target_weight")
        weight_value = float(weight) if isinstance(weight, (int, float)) and not isinstance(weight, bool) else None
        if action == "BUY":
            rating = message('report.buy.2') if (weight_value or 0) > 0 else message('report.watch.zero.weight')
        elif action == "SELL":
            rating = message('report.sell.2')
        else:
            rating = message('report.hold.wait.2')
        confidence = item.get("confidence")
        confidence_text = (
            f"{float(confidence):.0%}" if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else "-"
        )
        weight_text = f"{weight_value:.0%}" if weight_value is not None else "-"
        reason = re.sub(r"\s+", " ", str(item.get("reason") or "")).strip()
        conclusion = reason.split("。")[0][:90] if reason else "-"
        lines.append(
            f"| {_safe(item.get('symbol'), 20)} | {rating} | {confidence_text} | {weight_text} | {conclusion} |"
        )
    lines.append("")
    return lines


def _context_section(run: Mapping[str, Any]) -> List[str]:
    """Screening provenance, data quality and reproducibility caveats."""
    lines = [message('report.1.context.and.data.basis'), ""]
    screening = run.get("screening") if isinstance(run.get("screening"), Mapping) else None
    if screening:
        generated = _iso_dt(screening.get("generated_at"))
        started = _iso_dt(run.get("started_at"))
        age = None
        if generated is not None and started is not None:
            age = round((started - generated).total_seconds() / 60, 1)
        line = (
            f"{message('report.screening.generated.at')}{_safe(screening.get('generated_at'), 40)}{message('report.source')}{_safe(screening.get('source'), 60) or '-'}{message('report.candidates')}{screening.get('selected_count', '-')}{message('report.securities')}"
        )
        if age is not None:
            line += f"{message('report.age.at.start')}{age:.1f}{message('report.minutes')}"
        lines.append(line)
        if age is not None and age > 30:
            lines.append(message('report.screening.was.older.than.the.30.minute.ttl.at.round.start.candidates.may.be'))
    try:
        from engine import feedback

        started = _iso_dt(run.get("started_at"))
        ended = _iso_dt(run.get("completed_at")) or _iso_dt(run.get("updated_at"))
        quality = feedback.data_quality_summary(started, ended)
    except Exception:  # noqa: BLE001 - report must not depend on telemetry
        quality = {}
    if quality.get("snapshots"):
        rate = quality.get("gap_rate")
        rate_text = "-" if rate is None else f"{rate:.0%}"
        sources = "、".join(
            f"{name} {count}" for name, count in (quality.get("sources") or {}).items()
        ) or "-"
        lines.append(
            f"{message('report.data.quality.snapshots')}{quality.get('snapshots')}{message('report.remaining.gaps')}{quality.get('with_remaining_gaps')}{message('report.gap.rate')}{rate_text}{message('report.supplemental.sources')}{sources}"
        )
    else:
        lines.append(message('report.data.quality.no.telemetry.records.for.this.round'))
    lines.extend([
        message('report.data.basis.prices.and.financials.are.public.snapshots.at.collection.time.so'),
        message('report.reproducibility.llm.outputs.are.nondeterministic.identical.inputs.may.produ'),
        "",
    ])
    return lines


def _memory_section(run: Mapping[str, Any]) -> List[str]:
    """Previous decisions for the same symbols (memory-log style)."""
    symbols = {str(item) for item in (run.get("symbols") or []) if str(item)}
    if not symbols:
        return []
    try:
        from engine import feedback

        paths = sorted(feedback.feedback_dir().glob("round-*.json"))
    except Exception:  # noqa: BLE001
        return []
    latest: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(row.get("cycle_id")) == str(run.get("cycle_id")):
            continue
        stamp = str(row.get("completed_at") or row.get("started_at") or "")
        for decision in row.get("decisions") or []:
            if not isinstance(decision, Mapping):
                continue
            symbol = str(decision.get("symbol") or "")
            if symbol not in symbols:
                continue
            previous = latest.get(symbol)
            if previous is None or stamp > str(previous.get("stamp") or ""):
                latest[symbol] = {
                    "stamp": stamp,
                    "cycle_id": row.get("cycle_id"),
                    "action": decision.get("action"),
                    "confidence": decision.get("confidence"),
                }
    if not latest:
        return []
    lines = [
        message('report.1.previous.decisions'),
        "",
        message('report.the.latest.previous.decision.for.each.security.local.feedback.records.for.c'),
        "",
        message('report.security.previous.round.action.confidence.time'),
        "|---|---|---|---|---|",
    ]
    for symbol in sorted(latest):
        item = latest[symbol]
        confidence = item.get("confidence")
        confidence_text = (
            f"{float(confidence):.0%}" if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else "-"
        )
        lines.append(
            f"| {_safe(symbol, 20)} | {_safe(item.get('cycle_id'), 80)} | {_safe(item.get('action'), 20)} "
            f"| {confidence_text} | {_safe(item.get('stamp'), 40)} |"
        )
    lines.append("")
    return lines


def _risk_section(run: Mapping[str, Any], number: int = 5) -> List[str]:
    warnings = run.get("warnings")
    failed_agents = [
        value for value in (run.get("agents") or {}).values()
        if isinstance(value, Mapping) and value.get("status") == "failed"
    ]
    if not (isinstance(warnings, list) and warnings) and not failed_agents and not run.get("error"):
        return []
    lines = [f"## {_cn(number)}{message('report.risks.and.degradation')}", ""]
    if run.get("error"):
        lines.append(f"{message('report.round.error')}{_safe(run.get('error'), 500)}")
    if isinstance(warnings, list):
        for warning in warnings[:20]:
            lines.append(f"{message('report.degradation')}{_safe(warning, 400)}")
    if failed_agents:
        lines.append(f"{message('report.failed.tasks')}{len(failed_agents)}{message('report.')}")
        for agent in failed_agents[:20]:
            lines.append(
                f"  - {_safe(agent.get('label') or '-', 80)}（{_safe(agent.get('phase') or agent.get('stage') or '-', 40)}）：{_safe(agent.get('error') or message('report.no.reason.supplied'), 300)}"
            )
    lines.append("")
    return lines


def _log_section(run: Mapping[str, Any]) -> List[str]:
    logs = run.get("logs")
    if not isinstance(logs, list) or not logs:
        return []
    lines = [f"{message('report.appendix.latest.log.entries')}{min(len(logs), MAX_LOG_TAIL)}{message('report.entries')}", "", "```text"]
    for entry in logs[-MAX_LOG_TAIL:]:
        if not isinstance(entry, Mapping):
            continue
        lines.append(
            f"{_safe(entry.get('at'), 30)} {_safe(entry.get('level'), 8).upper():<5} "
            f"[{_safe(entry.get('stage'), 40)}] {_safe(entry.get('message'), 300)}"
        )
    lines.extend(["```", ""])
    return lines


def _brief_section(run: Mapping[str, Any]) -> List[str]:
    """Expand archived facts and every role's own reasoning, without another model call."""
    try:
        bundle = read_archived_stage(str(run.get("cycle_id") or ""), "research_briefs")
    except ValueError:
        return []
    if not isinstance(bundle, dict) or bundle.get("format") != "research-brief-v1":
        return []
    lines = [message('report.6.research.arguments.and.complete.facts'), "",
             message('report.facts.are.expanded.from.original.fields.each.role.s.arguments.countereviden'), "",
             message('report.shared.facts.each.id.expanded.once'), ""]

    def prose(value: Any) -> None:
        # No character cap here: a late counterargument must survive the report.
        lines.extend("> " + html.escape(part, quote=False) for part in str(value if value is not None else "").splitlines())
        lines.append("")

    def structured(value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, indent=2)
        # Model/source strings cannot terminate the code block.
        fence = "`" * (max([len(item) for item in re.findall(r"`+", payload)] + [2]) + 1)
        lines.extend([fence + "json", payload, fence, ""])

    for stage, errors in (bundle.get("errors") or {}).items():
        if errors:
            lines.extend([message('report.citation.validation.failed.stage.rejected') + _safe(stage, 80) + "）**", ""])
            for error in errors:
                prose(str(error.get("label") or "") + "：" + str(error.get("error") or ""))

    seen = set()
    for fact in bundle.get("facts") or []:
        if not isinstance(fact, dict) or fact.get("id") in seen:
            continue
        seen.add(fact.get("id"))
        lines.append("#### " + _safe(fact.get("id"), 500))
        lines.append("")
        prose(message('report.source.2') + str(fact.get("source") or "") + "；" + str(fact.get("title") or ""))
        try:
            structured(json.loads(fact.get("claim") or ""))
        except (TypeError, json.JSONDecodeError):
            prose(fact.get("claim"))

    labels = {"summary": message('report.conclusion'), "stance": message('report.stance'), "confidence": message('report.confidence'), "risks": message('report.risks.gaps'),
              "data_quality": message('report.data.quality'), "thesis": message('report.argument'), "verdict": message('report.research.verdict'), "reason": message('report.decision.rationale'),
              "open_risks": message('report.unresolved.risks'), "assessment": message('report.risk.assessment'), "approved": message('report.approved'),
              "adjustments": message('report.required.adjustments'), "decisions": message('report.decisions'), "cash_reserve_rationale": message('report.cash.allocation'),
              "evidence_ids": message('report.evidence.references'), "target_weight": message('report.target.weight'), "action": message('report.action')}
    for stage in ("base_research", "research_debate", "portfolio_draft", "risk_review", "final_decision"):
        rows = (bundle.get("stages") or {}).get(stage) or []
        if not rows:
            continue
        lines.extend(["### " + stage, ""])
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("value"), dict):
                continue
            lines.extend(["#### " + _safe(row.get("label"), 160), ""])
            for key, value in row["value"].items():
                if key in {"symbol", "role", "side"}:
                    continue
                if key == "arguments":
                    for index, argument in enumerate(value or [], 1):
                        lines.extend([f"{message('report.argument.2')}{index}**", ""])
                        prose(argument.get("inference"))
                        prose(message('report.evidence.2') + ", ".join(argument.get("evidence_refs") or []))
                        prose(message('report.counterevidence.objections') + str(argument.get("counterargument") or message('report.not.supplied')))
                        prose(message('report.invalidation.conditions') + str(argument.get("invalid_if") or message('report.not.supplied')))
                elif key == "supplemental_evidence":
                    if value:
                        lines.extend([message('report.additional.evidence.model.supplied.not.automatically.verified'), ""])
                        structured(value)
                else:
                    lines.extend(["**" + labels.get(key, key) + "**", ""])
                    if isinstance(value, (dict, list)):
                        structured(value)
                    else:
                        prose(value)
    return lines


@render_in_run_language
def render_round_report(
    run: Mapping[str, Any],
    *,
    goal: Optional[Mapping[str, Any]] = None,
    goal_history: Optional[Mapping[str, Any]] = None,
    archive_dir: Optional[str] = None,
) -> str:
    """Render the human-readable per-round report body (no header prefix)."""
    market = _safe(run.get("market"), 12).upper()
    label = _safe(run.get("label"), 40) or "analysis"
    status = str(run.get("status") or "unknown")
    status_labels = {
        "ready_for_execution": message('report.analysis.complete.awaiting.approval'),
        "completed": message('report.completed'), "failed": message('report.failed'), "cancelled": message('report.stopped'),
        "running": message('report.running'),
    }
    stages = run.get("stages") or {}
    done_stages = sum(
        1 for state in stages.values()
        if isinstance(state, Mapping) and state.get("status") == "completed"
    )
    agents = run.get("agents") or {}
    finished = [value for value in agents.values() if isinstance(value, Mapping) and value.get("status") == "completed"]
    failed = [value for value in agents.values() if isinstance(value, Mapping) and value.get("status") == "failed"]
    duration = None
    started = run.get("started_at")
    ended = run.get("completed_at")
    if not isinstance(ended, str):
        # A round sitting in ready_for_execution has no completed_at yet; the
        # last update is the honest end of the measured window.
        ended = run.get("updated_at") if run.get("status") in {"ready_for_execution", "cancelled"} else None
    if isinstance(started, str) and isinstance(ended, str):
        from engine.analysis_events import ms_between

        duration = ms_between(started, ended)

    header_lines: List[str] = [
        f"# {market} {label}{message('report.analysis.round.report')}{_safe(run.get('cycle_id'), 120)}",
        "",
        f"{message('report.round.status')}{status_labels.get(status, status)}  ",
        f"{message('report.stages')}{done_stages}/{len(stages)}{message('report.complete')}",
        f"{message('report.duration')}{_fmt_duration(duration)}  ",
        f"{message('report.tasks')}{len(finished)}{message('report.completed.2')}{len(failed)}{message('report.failed.total')}{len(agents)}  ",
        f"{message('report.evidence')}{run.get('evidence_count', 0)}{message('report.items')}",
        f"{message('report.securities.2')}{_safe(', '.join((str(item) for item in run.get('symbols') or [])) or message('report.screened.within.the.workflow'), 400)}  ",
        f"{message('report.security.source')}{_safe(run.get('symbols_source'), 40) or '-'}",
        "",
    ]
    # Sections are numbered by what is actually present, so the report never
    # shows a gap (e.g. jumping 二 -> 三 when no goal is attached).
    body: List[str] = []
    number = 1
    for block in (
        _summary_section(run),
        _goal_section(goal, goal_history, 1),
        _context_section(run),
        _decision_section(run, 4),
        ballot_section(run),
        _memory_section(run),
        _stage_section(run, 2),
        _agent_section(run, 3),
        _risk_section(run, 5),
        _brief_section(run),
    ):
        if not block:
            continue
        # Re-number to the next contiguous slot (each builder emits a
        # "## <n>、标题" heading; only the numeral is rewritten here).
        block = [re.sub(r"^##\s+(?:\S+?、|[0-9]+\. ?)?", f"## {_cn(number)}" + (". " if current_language() == "en" else "、"), block[0]), *block[1:]]
        body.extend(block)
        number += 1
    body.extend([] if run.get("research_study") else [
        f"## {_cn(number)}{message('report.this.report.executed.no.trades')}", "",
        message('report.this.is.an.analysis.round.submit.false.it.does.not.change.accounts.to.execu'),
        f"{message('report.submit.the.same.cycle.id')}{_safe(run.get('cycle_id'), 120)}{message('report.the.engine.verifies.decision.fingerprints.and.hard.risk.limits')}",
        "",
    ])
    lines = header_lines + body
    if archive_dir:
        lines.extend([
            message('report.appendix.untruncated.stage.outputs'), "",
            f"{message('report.complete.stage.results.before.the.workflow.s.1600.character.truncation.are.')}{_safe(archive_dir, 300)}`。",
            "",
        ])
    lines.extend(_log_section(run))
    lines.append(message('report.this.round.is.simulated.research.and.paper.trading.not.investment.advice'))
    return "\n".join(lines)


def _index_path() -> Path:
    return _reports_dir() / "index.json"


def _read_index() -> List[Dict[str, Any]]:
    path = _index_path()
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def read_index(*, market: str = "", limit: int = 50, status: str = "") -> List[Dict[str, Any]]:
    """Round-report index, newest first."""
    normalized_market = str(market or "").strip().lower()
    normalized_status = str(status or "").strip().lower()
    rows = [
        row for row in _read_index()
        if isinstance(row, Mapping)
        and (not normalized_market or str(row.get("market")) == normalized_market)
        and (not normalized_status or str(row.get("status")) == normalized_status)
    ]
    rows.sort(key=lambda row: str(row.get("generated_at") or ""), reverse=True)
    return [dict(row) for row in rows[: max(1, min(200, int(limit)))]]


def _update_index(entry: Mapping[str, Any]) -> None:
    directory = _reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    rows = [
        row for row in _read_index()
        if not (isinstance(row, Mapping) and row.get("cycle_id") == entry.get("cycle_id"))
    ]
    rows.append(dict(entry))
    rows.sort(key=lambda row: str(row.get("generated_at") or ""), reverse=True)
    target = _index_path()
    write_text_atomic(target, json.dumps(rows[:500], ensure_ascii=False, indent=2, default=str))


@render_in_run_language
def generate(
    run: Mapping[str, Any],
    *,
    goal: Optional[Mapping[str, Any]] = None,
    goal_history: Optional[Mapping[str, Any]] = None,
    stage_results: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Write the per-round report + archive + index entry.

    Returns a descriptor dict (also stored on the run as ``report_meta``).
    Never raises: a failed report must not fail an otherwise good round.
    """
    cycle_id = _safe(run.get("cycle_id"), 120)
    try:
        archive_dir = archive_stage_results(cycle_id, stage_results or {}) if stage_results else None
        if archive_dir is None:
            # The workflow archives each stage before checkpointing it.
            existing_archive = _analysis_dir() / "archive" / _slug(cycle_id)
            if existing_archive.is_dir() and any(existing_archive.glob("*.json")):
                archive_dir = str(existing_archive)
        body = render_round_report(
            run, goal=goal, goal_history=goal_history, archive_dir=archive_dir,
        )
        target = round_report_path(run)
        title = (
            f"# {_safe(run.get('market'), 12).upper()} {_safe(run.get('label'), 40)}{message('report.analysis.round.report.generated.at')}{_now()}{message('report.mode.manual.fixed.workflow')}"
        )
        # Strip the renderer's own H1 so the prefix owns the title.
        body_without_h1 = body.split("\n", 1)[1].lstrip("\n") if body.startswith("# ") else body
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(title + body_without_h1 + "\n", encoding="utf-8")
        size = target.stat().st_size
        # Analysis-cycle archive (structured) alongside the report.
        cycle_archive = _analysis_dir() / "reports"
        try:
            cycle_archive.mkdir(parents=True, exist_ok=True)
            cycle_target = cycle_archive / f"{target.stem}-cycle.md"
            cycle_target.write_text(body, encoding="utf-8")
        except OSError:
            cycle_target = None
        descriptor = {
            "round_report": str(target),
            "cycle_report": str(cycle_target) if cycle_target else None,
            "archive_dir": archive_dir,
            "generated_at": _now(),
            "bytes": size,
        }
        _update_index({
            "cycle_id": cycle_id,
            "market": run.get("market"),
            "label": run.get("label"),
            "status": run.get("status"),
            "symbols": list(run.get("symbols") or []),
            "symbols_source": run.get("symbols_source"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("completed_at"),
            "evidence_count": run.get("evidence_count", 0),
            "decisions_count": len(run.get("decisions") or []) if isinstance(run.get("decisions"), list) else 0,
            "agents_total": len(run.get("agents") or {}),
            "goal_id": run.get("goal_id"),
            "goal_score": (goal_history or {}).get("weighted_score") if goal_history else None,
            "report_file": target.name,
            "report_bytes": size,
            "generated_at": descriptor["generated_at"],
        })
        return descriptor
    except Exception as exc:  # noqa: BLE001 - auxiliary record, never fatal
        logger.exception("[ANALYSIS-REPORT:%s] generation failed", cycle_id)
        return {"error": str(exc)[:500], "generated_at": _now()}


def _within(directory: Path, candidate: Path) -> bool:
    try:
        resolved = candidate.resolve()
        root = directory.resolve()
    except OSError:
        return False
    return resolved == root or root in resolved.parents


def _scheduled_report_file(cycle_id: str) -> str:
    """Resolve the scheduler's date/market/label filename for a saved round."""
    match = re.fullmatch(r"([0-9]{8})T([0-9]{4})-(cn|hk|us|etf)-(close|[0-9]{4})", cycle_id)
    if match is None:
        return ""
    day, clock, market, label = match.groups()
    if label not in {clock, "close"}:
        return ""

    from engine import analysis_runs

    run = analysis_runs.get(cycle_id)
    if not run or run.get("cycle_id") != cycle_id or run.get("market") != market or run.get("label") != label:
        return ""
    if run.get("status") not in {"ready_for_execution", "completed", "failed", "cancelled"}:
        return ""
    return f"{day}-{market}-{label}.md"


def read_report_content(*, cycle_id: str = "", file: str = "") -> Dict[str, Any]:
    """Read one report body by cycle id or by file name.

    Path traversal is rejected twice: the file name must match a strict
    allow-list pattern, and the resolved path must stay inside the reports
    directory (or the analysis archive).
    """
    directory = _reports_dir()
    if cycle_id:
        match = next(
            (row for row in _read_index() if isinstance(row, Mapping) and row.get("cycle_id") == cycle_id),
            {},
        )
        file = str(match.get("report_file") or "") or _scheduled_report_file(cycle_id)
        if not file:
            raise KeyError(f"report not found for cycle_id: {cycle_id}")
    name = str(file or "").strip()
    if not name:
        raise ValueError(message('report.provide.cycle.id.or.file'))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.md", name):
        raise ValueError(message('report.invalid.report.filename'))
    candidate = directory / name
    if not _within(directory, candidate):
        raise ValueError(message('report.invalid.report.path'))
    if not candidate.is_file():
        raise KeyError(f"{message('report.report.file.does.not.exist')}{name}")
    text = candidate.read_text(encoding="utf-8")
    return {
        "file": name,
        "path": str(candidate),
        "bytes": len(text.encode("utf-8")),
        "content": text,
    }
