from __future__ import annotations
from engine.localization import message, current_language, render_with_language, render_in_run_language, output_language

import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from engine.server_mode import is_server_mode
from engine.trading.sessions import scheduled_slot

from apscheduler.schedulers.background import BackgroundScheduler as _BgScheduler
from apscheduler.triggers.cron import CronTrigger

from engine.config import cfg
from engine.portfolio import account
from engine.runtime_lock import ProcessLease, atomic_claim

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
from engine.paths import runtime_dir
REPORT_DIR = runtime_dir() / "reports"
SCHEDULER_LOCK = runtime_dir() / "scheduler.lock"
_active_scheduler: Optional[_BgScheduler] = None


class _QuietSettingsRefresh(logging.Filter):
    def filter(self, record):
        return record.levelno >= logging.WARNING or ".refresh_settings (" not in record.getMessage()

# ── cycle runner plug (AI Trading Automation 2.0) ─────────────────────────────────
#
# The AI decision layer moved to the DSH app. The engine scheduler keeps the
# market-hours triggering, report/reflection/notification lifecycle and the
# fail-safe execution boundaries. The DSH bridge (P3) registers a runner that
# spawns a headless DSH session for one round and returns the cycle result.
#
# Runner contract (see docs/ENGINE_API.md):
#   runner(market: str, cycle_type: str, context: dict) -> dict
#   context keys: label, time_str, scheduled_at, catch_up, now, macro_excerpt,
#                 optimizer_hint, account, progress_callback
#   result keys:  status ("generated"|"skipped"|"error"), reason/error,
#                 report_text (optional AI summary), decisions (optional list),
#                 execution {fills, rejected}, screening, mandate, audit_file,
#                 warnings, degraded_mode, control
_cycle_runner: Optional[Callable[[str, str, Mapping[str, Any]], Dict[str, Any]]] = None
_cycle_runner_lock = threading.RLock()


def set_cycle_runner(runner: Optional[Callable[[str, str, Mapping[str, Any]], Dict[str, Any]]]) -> None:
    """Register (or clear) the cycle runner provided by the DSH bridge."""
    global _cycle_runner
    with _cycle_runner_lock:
        _cycle_runner = runner


def _run_engine_cycle(market: str, cycle_type: str, context: Mapping[str, Any]) -> Dict[str, Any]:
    """Execute one round through the registered runner; fail soft when absent."""
    with _cycle_runner_lock:
        runner = _cycle_runner
    if runner is None:
        return {
            "status": "skipped",
            "reason": "cycle_runner_unavailable",
            "error": "自主轮次执行器未注册（DSH bridge，P3 阶段落地）；行情/选股/组合等只读能力不受影响",
        }
    try:
        return dict(runner(market, cycle_type, dict(context)) or {})
    except Exception as exc:
        logger.exception("[CYCLE:%s] runner failed", market)
        return {"status": "error", "error": str(exc)[:500]}


class _LockedScheduler(_BgScheduler):
    def __init__(self, *args: Any, process_lease: ProcessLease, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._process_lease = process_lease

    def shutdown(self, wait: bool = True) -> None:
        global _active_scheduler
        try:
            super().shutdown(wait=wait)
        finally:
            if _active_scheduler is self:
                _active_scheduler = None
            self._process_lease.release()


def _timezone() -> ZoneInfo:
    return ZoneInfo(cfg.schedule.get("timezone", "Asia/Shanghai"))


def _now(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(_timezone())
    if value.tzinfo is None:
        return value.replace(tzinfo=_timezone())
    return value.astimezone(_timezone())


def _normalize_days(value: Any, default: str = "1-5") -> str:
    """Return an APScheduler numeric day-of-week expression (Monday is 0)."""
    if value is None or value == "":
        return default

    parts = value if isinstance(value, (list, tuple, set)) else str(value).split(",")
    days = set()
    for part in parts:
        text = str(part).strip()
        if not text:
            continue
        if "-" in text:
            start_text, end_text = text.split("-", 1)
            start, end = int(start_text), int(end_text)
            if start > end:
                raise ValueError(f"Invalid day-of-week range: {text}")
            days.update(range(start, end + 1))
        else:
            days.add(int(text))

    if not days or min(days) < 0 or max(days) > 6:
        raise ValueError(f"APScheduler day-of-week must be between 0 and 6: {value}")

    ordered = sorted(days)
    ranges = []
    start = previous = ordered[0]
    for day in ordered[1:]:
        if day == previous + 1:
            previous = day
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = day
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def _expand_days(expression: str) -> set[int]:
    days: set[int] = set()
    if expression == "*":
        return set(range(7))
    for part in expression.split(","):
        if "-" in part:
            start, end = (int(value) for value in part.split("-", 1))
            days.update(range(start, end + 1))
        elif part:
            days.add(int(part))
    return days


def _day_of_week(market: str, time_str: str) -> str:
    """Map Beijing-time jobs to the relevant market's trading weekdays."""
    schedule = cfg.schedule
    if not schedule.get("weekdays_only", True):
        return "*"

    hour = int(str(time_str).split(":", 1)[0])
    if market.lower() == "us" and hour < 12:
        return _normalize_days(schedule.get("us_early_morning_days"), default="1-5")
    return "0-4"


class _ExchangeTrigger(CronTrigger):
    """Compute each next slot independently, including US half-days and DST."""
    def __init__(self, market, configured):
        super().__init__(timezone=_timezone())
        self.market = market
        self.configured = configured

    def get_next_fire_time(self, previous_fire_time, now):
        lower = (previous_fire_time + timedelta(seconds=1) if previous_fire_time else now).astimezone(self.timezone)
        for offset in range(32):
            anchor = _scheduled_datetime(lower + timedelta(days=offset), self.configured)
            slot = scheduled_slot(self.market, self.configured, anchor)
            if slot and slot >= lower:
                return slot
        return None


def _server_slot(market, current, configured):
    anchor = _scheduled_datetime(current, configured)
    return scheduled_slot(market, configured, anchor) if is_server_mode() else anchor


def _cron_trigger(market: str, time_str: str) -> CronTrigger:
    if is_server_mode():
        return _ExchangeTrigger(market, time_str)
    hour_text, minute_text = str(time_str).split(":", 1)
    return CronTrigger(
        day_of_week=_day_of_week(market, str(time_str)),
        hour=int(hour_text),
        minute=int(minute_text),
        timezone=cfg.schedule.get("timezone", "Asia/Shanghai"),
    )


def _market_config(market: str) -> Dict[str, Any]:
    return cfg.market_config(market)


def _round_report_path(market: str, label: str, value: Optional[datetime] = None) -> Path:
    date = _now(value).strftime("%Y%m%d")
    return REPORT_DIR / f"{date}-{market}-{label}.md"


@render_with_language
def _write_report(path: Path, title: str, content: str, generated_at: datetime, catch_up: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if catch_up:
        run_mode = message('cycle.startup.catch.up')
    elif any((marker in path.stem for marker in ('-manual-', '-chat-', '-button-', '-agent-'))):
        run_mode = message('cycle.manual.round')
    else:
        run_mode = message('cycle.automatic.schedule')
    prefix = f"# {title}{message('cycle.generated.at')}{generated_at.isoformat(timespec='seconds')}{message('cycle.mode')}{run_mode}\n\n"
    path.write_text(prefix + content.strip() + '\n', encoding='utf-8')


def _action_label(action: Any) -> str:
    if str(action).upper() == "WATCH":
        return "Watch" if current_language() == "en" else "观察"
    return {'BUY': message('cycle.buy.increase'), 'SELL': message('cycle.sell.reduce'), 'HOLD': message('cycle.hold.wait')}.get(str(action or 'HOLD').upper(), message('cycle.hold.wait'))


def _decision_section(autonomous: Mapping[str, Any]) -> str:
    chair = autonomous.get('chair') if isinstance(autonomous.get('chair'), Mapping) else {}
    decisions = chair.get('decisions', autonomous.get('decisions', [])) or []
    held = {str(item.get('code', '')).upper() for item in autonomous.get('account_before', {}).get('holdings', []) if item.get('code')}
    selected = {str(value).upper() for value in autonomous.get('screening', {}).get('selected_symbols', [])}
    by_symbol = {str(item.get('symbol', '')).upper(): item for item in decisions if isinstance(item, Mapping) and item.get('symbol')}
    excluded = set()
    symbol_errors: Dict[str, Any] = {}
    mandate = autonomous.get('mandate', {}) if isinstance(autonomous.get('mandate'), Mapping) else {}
    symbols = list(dict.fromkeys([*sorted(selected), *sorted(held), *by_symbol]))
    lines = [message('cycle.round.mandate'), '']
    if mandate:
        lines.extend([f"{message('cycle.strategy')}{mandate.get('display_name', mandate.get('profile', message('cycle.unknown')))}", f"{message('cycle.objective')}{mandate.get('objective', message('cycle.not.recorded'))}", f"{message('cycle.version')}{mandate.get('risk_policy_version', message('cycle.not.recorded'))}", ''])
    else:
        lines.extend([message('cycle.no.mandate.snapshot.recorded.for.this.round'), ''])
    lines.extend([message('cycle.final.decisions.by.security'), '', message('cycle.security.role.decision.confidence.rationale'), '|---|---|---|---:|---|'])
    for symbol in symbols:
        decision = by_symbol.get(symbol)
        identities = []
        if symbol in selected:
            identities.append(message('cycle.round.candidate'))
        if symbol in held:
            identities.append(message('cycle.existing.holding'))
        confidence = decision.get('confidence') if decision else None
        confidence_text = f'{float(confidence):.0%}' if isinstance(confidence, (int, float)) else '-'
        if decision:
            action_text = _action_label(decision.get('action'))
            reason_value = decision.get('reason', message('cycle.no.rationale.supplied'))
        elif symbol in excluded:
            action_text = message('cycle.research.failed.excluded')
            reason_value = symbol_errors.get(symbol, message('cycle.per.security.research.failed.excluded.from.portfolio.decisions'))
        else:
            action_text = message('cycle.no.decision')
            reason_value = message('cycle.analysis.was.blocked.or.failed.no.decision.was.generated.for.this.security')
        reason = str(reason_value).replace('|', '/')[:240]
        lines.append(f"| {symbol} | {'、'.join(identities) or message('cycle.research.universe')} | {action_text} | {confidence_text} | {reason} |")
    if not symbols:
        lines.append(message('cycle.no.valid.securities.insufficient.screening.or.price.data'))
    execution = autonomous.get('execution', {}) if isinstance(autonomous.get('execution'), Mapping) else {}
    lines.extend(['', message('cycle.paper.execution.results'), ''])
    fills = execution.get('fills', []) if isinstance(execution, Mapping) else []
    rejected = execution.get('rejected', []) if isinstance(execution, Mapping) else []
    if fills:
        for fill in fills:
            lines.append(f"{message('cycle.filled')}{fill.get('code')} {_action_label(fill.get('action'))} {fill.get('shares', 0)}{message('cycle.shares.price')}{fill.get('price', fill.get('fill_price', '-'))}。")
    else:
        lines.append(message('cycle.no.simulated.fills.in.this.round'))
    for item in rejected:
        lines.append(f"{message('cycle.rejected.order')}{item.get('code', item.get('symbol', '-'))}{message('cycle.reason')}{item.get('reason', message('cycle.unknown'))}。")
    return '\n'.join(lines)


def _fallback_report_text(cycle: Mapping[str, Any], cycle_type: str) -> str:
    if cycle.get('status') == 'skipped':
        return f"{message('cycle.autonomous.analysis.was.not.run')}{cycle.get('reason') or cycle.get('error') or message('cycle.runner.not.ready')}。"
    if cycle.get('status') == 'error':
        return f"{message('cycle.autonomous.analysis.failed')}{cycle.get('error') or message('cycle.unknown.error')}。"
    return f"{cycle_type}{message('cycle.round.completed')}"


def _record_runner_failure(market, context, cycle):
    """Keep a failed slot visible even if the worker died before admission."""
    if cycle.get("status") != "error" or not is_server_mode():
        return
    try:
        from engine import analysis_runs
        from engine.dsh_bridge import _cycle_id
        key = _cycle_id(market, context)
        if analysis_runs.get(key) is None:
            analysis_runs.start_or_resume(dict(cycle_id=key, market=market, label=context["label"],
                                               symbols=[], symbols_source="screening", submit=True))
            analysis_runs.finish(dict(cycle_id=key, error=str(cycle.get("error") or "Worker failed")[:500]), failed=True)
    except Exception:
        logger.exception("Failed to record worker interruption for %s", market)


@render_in_run_language
def _build_report_content(cycle: Mapping[str, Any], cycle_type: str) -> str:
    summary = cycle.get("report_text")
    if isinstance(summary, str) and summary.strip():
        content = summary.strip()
    else:
        content = _fallback_report_text(cycle, cycle_type)
    if cycle.get("automatic_retry"):
        note = ("Automatic retry (2/2) after the first attempt returned no decision."
                if cycle.get("output_language") == "en" else "首轮未形成决策，已自动补跑一次（2/2）。")
        content = note + "\n\n" + content
    from engine.analysis_reports import ballot_section
    ballot = ballot_section(cycle)
    if cycle.get("research_study"):
        title = "Read-only closing study · No orders" if cycle.get("output_language")=="en" else "收盘对照研究 · 仅记录，不提交订单"
        content = f"**{title} · {cycle['research_study']}**\n\n{content}"
    return content + "\n\n" + _decision_section(cycle) + "\n".join(["", *ballot])


@render_with_language
def _deliver_completed_report(path: Path, title: str, content: str, market: str, label: str) -> Dict[str, Any]:
    try:
        from engine.notifications import deliver_report

        return deliver_report(
            title=title,
            content=content,
            report_path=path,
            metadata={"market": market, "label": label, "output_language":current_language()},
        )
    except Exception as exc:
        logger.exception("[NOTIFY:%s] report delivery failed", market)
        return {"status": "error", "error": str(exc)[:500]}


def _account_context(market: str) -> Dict[str, Any]:
    acct = account.account(market)
    holdings = acct.get("holdings", [])
    snapshots = []
    if holdings:
        from engine.data import fetcher

        for holding in holdings[:12]:
            code = holding.get("code")
            if not code:
                continue
            try:
                snapshots.append({"code": code, "snapshot": fetcher.snapshot(str(code))})
            except Exception as exc:
                snapshots.append({"code": code, "error": str(exc)})
    return {"account": acct, "holding_snapshots": snapshots}


def _latest_macro_excerpt() -> str:
    try:
        from engine.macro import latest_brief

        brief = latest_brief()
        return brief["content"][:6000] if brief else ""
    except Exception:
        return ""


def _record_reflection(market: str, report_path: Path, cycle: Mapping[str, Any], trigger: str) -> Dict[str, Any]:
    try:
        from engine.investment.mandate import get_mandate
        from engine.investment.reflection import InvestmentReflectionService

        service = InvestmentReflectionService()
        outcome_evaluations = service.evaluate_pending(market)
        reflection = service.reflect_cycle(
            {"status": "generated", "market": market, "report": str(report_path), "autonomous": dict(cycle)},
            mandate=get_mandate(),
            trigger=trigger,
        )
        return {"reflection": reflection, "outcome_evaluations": outcome_evaluations}
    except Exception as exc:
        logger.exception("[REFLECTION:%s] failed", market)
        return {"reflection": {"status": "error", "error": str(exc)}, "outcome_evaluations": []}


def _cycle_result_summary(cycle: Mapping[str, Any]) -> Dict[str, Any]:
    execution = cycle.get("execution", {}) if isinstance(cycle.get("execution"), Mapping) else {}
    return {
        "status": cycle.get("status"),
        "reason": cycle.get("reason"),
        "error": cycle.get("error"),
        "warnings": cycle.get("warnings", []),
        "degraded_mode": cycle.get("degraded_mode"),
        "control": cycle.get("control"),
        "audit_file": cycle.get("audit_file"),
        "automatic_retry": cycle.get("automatic_retry", False),
        "fills": execution.get("fills", []),
    }


def _run_slot(market, kind, context, scheduled_job):
    if scheduled_job and is_server_mode() and not context.get("catch_up") and context.get("trigger", "scheduled") == "scheduled":
        from engine.scheduled_retry import run_slot
        return run_slot(market, kind, context, _run_engine_cycle)
    return _run_engine_cycle(market, kind, context)


def _run_intraday_job(
    market: str,
    time_str: str,
    label: str,
    *,
    catch_up: bool = False,
    trigger: str = "scheduled",
    scheduled_job: bool = False,
    now: Optional[datetime] = None,
    scheduled_at: Optional[datetime] = None,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    current = _now(now)
    scheduled = _now(scheduled_at) if scheduled_at is not None else _scheduled_reference(current, time_str)
    path = _round_report_path(market, label, scheduled)
    with atomic_claim(path.with_suffix(path.suffix + ".lock")) as claimed:
        if not claimed:
            return {"status": "exists" if path.exists() else "in_progress", "market": market, "label": label, "report": str(path)}
        if path.exists():
            return {"status": "exists", "market": market, "label": label, "report": str(path)}

        logger.info("[INTRADAY:%s] %s started (scheduled %s, catch_up=%s)", market, label, scheduled.isoformat(), catch_up)
        macro = _latest_macro_excerpt()
        context: Dict[str, Any] = {
            "label": label,
            "output_language": output_language(),
            "time_str": time_str,
            "scheduled_at": scheduled,
            "catch_up": catch_up,
            "trigger": trigger,
            "now": current,
            "macro_excerpt": macro,
            "account": _account_context(market),
            "progress_callback": progress_callback,
        }
        if progress_callback is not None:
            progress_callback("正在执行投资轮次（DSH 决策桥）…")
        cycle = _run_slot(market, "intraday", context, scheduled_job)
        _record_runner_failure(market, context, cycle)
        cycle.setdefault("output_language", context["output_language"])
        report_content = _build_report_content(cycle, "intraday")
        report_title = f"{market.upper()} {label} " + ("Full investment round report" if cycle["output_language"] == "en" else "完整投资轮次报告")
        _write_report(path, report_title, report_content, current, catch_up, language=cycle["output_language"])
        notification = _deliver_completed_report(path, report_title, report_content, market, label, language=cycle["output_language"])
        reflection_meta = _record_reflection(
            market, path, cycle, "catch-up" if catch_up else ("manager" if label.startswith(("agent", "button")) else "scheduler")
        )
        logger.info("[INTRADAY:%s] %s report written: %s", market, label, path)
        return {
            "status": "generated",
            "market": market,
            "label": label,
            "report": str(path),
            "notification": notification,
            **reflection_meta,
            "autonomous": _cycle_result_summary(cycle),
        }


def _run_close_job(
    market: str,
    time_str: str,
    *,
    catch_up: bool = False,
    scheduled_job: bool = False,
    now: Optional[datetime] = None,
    scheduled_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    current = _now(now)
    scheduled = _now(scheduled_at) if scheduled_at is not None else _scheduled_reference(current, time_str)
    path = _round_report_path(market, "close", scheduled)
    with atomic_claim(path.with_suffix(path.suffix + ".lock")) as claimed:
        if not claimed:
            return {"status": "exists" if path.exists() else "in_progress", "market": market, "label": "close", "report": str(path)}
        if path.exists():
            return {"status": "exists", "market": market, "label": "close", "report": str(path)}

        logger.info("[CLOSE:%s] started (scheduled %s, catch_up=%s)", market, scheduled.isoformat(), catch_up)
        optimizer_result: Dict[str, Any]
        try:
            from engine.optimizer.runner import compact_result, run_optimizer

            optimizer_result = compact_result(run_optimizer(market=market, now=current))
        except Exception as exc:
            optimizer_result = {"error": str(exc)}
        macro = _latest_macro_excerpt()
        context: Dict[str, Any] = {
            "label": "close",
            "output_language": output_language(),
            "time_str": time_str,
            "scheduled_at": scheduled,
            "catch_up": catch_up,
            "now": current,
            "macro_excerpt": macro,
            "optimizer_hint": optimizer_result,
            "account": _account_context(market),
            "progress_callback": None,
        }
        cycle = _run_slot(market, "close", context, scheduled_job)
        _record_runner_failure(market, context, cycle)
        cycle.setdefault("output_language", context["output_language"])
        report_content = _build_report_content(cycle, "close")
        report_title = f"{market.upper()} " + ("Closing investment round report" if cycle["output_language"] == "en" else "收盘完整投资轮次报告")
        _write_report(path, report_title, report_content, current, catch_up, language=cycle["output_language"])
        notification = _deliver_completed_report(path, report_title, report_content, market, "close", language=cycle["output_language"])
        reflection_meta = {} if cycle.get("research_study") else _record_reflection(
            market, path, cycle, "catch-up" if catch_up else "scheduler-close"
        )
        logger.info("[CLOSE:%s] report written: %s", market, path)
        return {
            "status": "generated",
            "market": market,
            "label": "close",
            "report": str(path),
            "notification": notification,
            **reflection_meta,
            "autonomous": _cycle_result_summary(cycle),
        }


def _auto_rounds_enabled() -> bool:
    try:
        cfg.reload_if_changed()
    except OSError:
        return False
    return cfg.autonomous.get("enabled", False) is True and cfg.schedule.get("auto_rounds_enabled", True) is True


def _build_intraday_job(market: str, time_str: str, label: str):
    def job() -> None:
        if not _auto_rounds_enabled():
            logger.info("[INTRADAY:%s] skipped because schedule.auto_rounds_enabled is false", market)
            return
        if str(cfg.autonomous.get("operation_mode", "automatic")).lower() != "automatic":
            logger.info("[INTRADAY:%s] skipped because operation_mode is manual", market)
            return
        current = _now()
        slot = _server_slot(market, current, time_str) if is_server_mode() else _scheduled_reference(current, time_str)
        if not slot or market not in cfg.enabled_markets:
            return
        _run_intraday_job(
            market,
            slot.strftime("%H:%M"),
            slot.strftime("%H%M") if is_server_mode() else label,
            scheduled_at=slot,
            scheduled_job=True,
        )

    return job


def _build_close_job(market: str, time_str: str):
    def job() -> None:
        if not _auto_rounds_enabled():
            logger.info("[CLOSE:%s] skipped because schedule.auto_rounds_enabled is false", market)
            return
        if str(cfg.autonomous.get("operation_mode", "automatic")).lower() != "automatic":
            logger.info("[CLOSE:%s] skipped because operation_mode is manual", market)
            return
        current = _now()
        slot = _server_slot(market, current, time_str) if is_server_mode() else _scheduled_reference(current, time_str)
        if not slot or market not in cfg.enabled_markets:
            return
        _run_close_job(
            market,
            slot.strftime("%H:%M"),
            scheduled_at=slot,
            scheduled_job=True,
        )

    return job


def _run_macro_job() -> None:
    from engine.macro import run_daily

    result = run_daily()
    logger.info("[MACRO] %s", result)


def _scheduled_datetime(current: datetime, time_str: str) -> datetime:
    hour, minute = (int(value) for value in str(time_str).split(":", 1))
    return current.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _scheduled_reference(current: datetime, time_str: str) -> datetime:
    """Infer the intended fire time for a regular job, including midnight misfires."""
    scheduled = _scheduled_datetime(current, time_str)
    if scheduled > current and scheduled - current > timedelta(hours=12):
        scheduled -= timedelta(days=1)
    return scheduled


def planned_catch_up(now: Optional[datetime] = None, markets: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    current = _now(now)
    selected = list(markets or cfg.schedule.get("catch_up_markets") or ["cn"])
    grace = int(cfg.schedule.get("catch_up_grace_minutes", 480))
    planned: List[Dict[str, Any]] = []

    for market in selected:
        if market not in cfg.enabled_markets:
            continue
        for time_str in cfg.intraday_times(market) or []:
            time_text = str(time_str)
            if current.weekday() not in _expand_days(_day_of_week(market, time_text)):
                continue
            scheduled = _server_slot(market, current, time_text)
            if not scheduled:
                continue
            label = scheduled.strftime("%H%M")
            age = (current - scheduled).total_seconds() / 60
            if 0 <= age <= grace and not _round_report_path(market, label, scheduled).exists():
                planned.append({"kind": "intraday", "market": market, "time": time_text, "label": label, "scheduled": scheduled})
        close_time = str(cfg.close_time(market) or "")
        if close_time and current.weekday() in _expand_days(_day_of_week(market, close_time)):
            scheduled = _server_slot(market, current, close_time)
            if not scheduled:
                continue
            age = (current - scheduled).total_seconds() / 60
            if 0 <= age <= grace and not _round_report_path(market, "close", scheduled).exists():
                planned.append({"kind": "close", "market": market, "time": close_time, "label": "close", "scheduled": scheduled})
    return sorted(planned, key=lambda item: item["scheduled"])


def run_catch_up(markets: Optional[Sequence[str]] = None, *, include_macro: bool = True, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    current = _now(now)
    results: List[Dict[str, Any]] = []
    if include_macro:
        macro_time = str(cfg.schedule.get("macro_daily_time", "08:00"))
        if _scheduled_datetime(current, macro_time) <= current:
            try:
                from engine.macro import run_daily

                results.append({"kind": "macro", **run_daily(now=current)})
            except Exception as exc:
                logger.exception("Macro startup catch-up failed")
                results.append({"kind": "macro", "status": "error", "error": str(exc)})

    if not _auto_rounds_enabled():
        return results
    if str(cfg.autonomous.get("operation_mode", "automatic")).lower() != "automatic":
        return results

    for item in planned_catch_up(current, markets):
        try:
            if item["kind"] == "close":
                result = _run_close_job(
                    item["market"],
                    item["time"],
                    catch_up=True,
                    now=current,
                    scheduled_at=item["scheduled"],
                )
            else:
                result = _run_intraday_job(
                    item["market"],
                    item["time"],
                    item["label"],
                    catch_up=True,
                    now=current,
                    scheduled_at=item["scheduled"],
                )
            results.append({"kind": item["kind"], **result})
        except Exception as exc:
            logger.exception("Catch-up failed for %s", item)
            results.append({"kind": item["kind"], "market": item["market"], "label": item["label"], "status": "error", "error": str(exc)})
    return results


def start(*, catch_up: bool = True, include_macro: bool = True) -> _BgScheduler:
    executor_log = logging.getLogger("apscheduler.executors.default")
    if not any(isinstance(item, _QuietSettingsRefresh) for item in executor_log.filters):
        executor_log.addFilter(_QuietSettingsRefresh())
    global _active_scheduler
    lease = ProcessLease(SCHEDULER_LOCK)
    lease.acquire()
    misfire_seconds = max(60, int(cfg.schedule.get("catch_up_grace_minutes", 480)) * 60)
    scheduler = _LockedScheduler(
        timezone=cfg.schedule.get("timezone", "Asia/Shanghai"),
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": misfire_seconds},
        process_lease=lease,
    )
    try:
        if _auto_rounds_enabled():
            for market in cfg.enabled_markets:
                for time_str in cfg.intraday_times(market) or []:
                    time_text = str(time_str)
                    label = time_text.replace(":", "")
                    scheduler.add_job(_build_intraday_job(market, time_text, label), trigger=_cron_trigger(market, time_text), id=f"{market}-{label}", replace_existing=True)
                close_time = str(cfg.close_time(market) or "")
                if close_time:
                    scheduler.add_job(_build_close_job(market, close_time), trigger=_cron_trigger(market, close_time), id=f"{market}-close", replace_existing=True)

        if include_macro:
            macro_time = str(cfg.schedule.get("macro_daily_time", "08:00"))
            macro_hour, macro_minute = (int(value) for value in macro_time.split(":", 1))
            scheduler.add_job(
                _run_macro_job,
                trigger=CronTrigger(hour=macro_hour, minute=macro_minute, timezone=cfg.schedule.get("timezone", "Asia/Shanghai")),
                id="macro-daily",
                replace_existing=True,
            )
        if is_server_mode():
            from engine.trading.protection import monitor
            from engine.scheduled_retry import recover_pending
            scheduler.add_job(recover_pending, trigger="interval", minutes=1, id="scheduled-resume",
                              max_instances=1, misfire_grace_time=30, coalesce=True)
            from engine.analysis_rounds import recover_on_startup
            from apscheduler.executors.pool import ThreadPoolExecutor
            # Long model calls must not occupy the last slot of the protective worker.
            if os.getenv("ATA_EXTERNAL_PROTECTION") != "1":
                scheduler.add_executor(ThreadPoolExecutor(max_workers=1), alias="protection")
                scheduler.add_job(monitor, trigger="interval", minutes=5, id="paper-protection",
                                  executor="protection", max_instances=1, misfire_grace_time=60, coalesce=True)
            from engine.research_paths import capture
            scheduler.add_executor(ThreadPoolExecutor(max_workers=1), alias="comparison")
            scheduler.add_job(capture, trigger="interval", minutes=5, id="watch-quotes",
                              executor="comparison", max_instances=1, misfire_grace_time=60, coalesce=True)
            scheduler.add_job(recover_on_startup, trigger="interval", minutes=10, id="scheduled-reconciliation",
                              kwargs={"scheduled_only": True}, max_instances=1, misfire_grace_time=60, coalesce=True)
        scheduler.start()
        _active_scheduler = scheduler
        # Refresh independent scheduler processes after a Settings save. A
        # changed schedule only changes future jobs; it never triggers catch-up.
        import json
        revision = json.dumps([cfg.schedule, cfg.enabled_markets, cfg.autonomous.get("enabled")], sort_keys=True)
        def refresh_settings():
            nonlocal revision
            try:
                cfg.reload_if_changed()
                current = json.dumps([cfg.schedule, cfg.enabled_markets, cfg.autonomous.get("enabled")], sort_keys=True)
                if current == revision:
                    return
                for job in scheduler.get_jobs():
                    if job.id.startswith(("cn-", "hk-", "us-", "etf-")) or job.id in {"macro-daily", "startup-catch-up"}:
                        scheduler.remove_job(job.id)
                if _auto_rounds_enabled():
                    for market in cfg.enabled_markets:
                        for at in cfg.intraday_times(market):
                            label = str(at).replace(":", "")
                            scheduler.add_job(_build_intraday_job(market, str(at), label), trigger=_cron_trigger(market, str(at)), id=f"{market}-{label}", replace_existing=True)
                        at = cfg.close_time(market)
                        if at:
                            scheduler.add_job(_build_close_job(market, str(at)), trigger=_cron_trigger(market, str(at)), id=f"{market}-close", replace_existing=True)
                if include_macro:
                    hour, minute = map(int, str(cfg.schedule.get("macro_daily_time", "08:00")).split(":"))
                    scheduler.add_job(_run_macro_job, trigger=CronTrigger(hour=hour, minute=minute, timezone=cfg.schedule.get("timezone", "Asia/Shanghai")), id="macro-daily", replace_existing=True)
                revision = current
            except Exception:
                logger.exception("Could not apply updated scheduler settings")
        scheduler.add_job(refresh_settings, trigger="interval", seconds=2, id="settings-refresh", replace_existing=True)
        if catch_up and _auto_rounds_enabled():
            scheduler.add_job(
                run_catch_up,
                trigger="date",
                run_date=_now() + timedelta(seconds=1),
                kwargs={"include_macro": include_macro},
                id="startup-catch-up",
                replace_existing=True,
            )
    except Exception:
        lease.release()
        raise
    logger.info("Scheduler started with %d jobs", len(scheduler.get_jobs()))
    return scheduler


def run_investment_cycle(
    market: str = "cn",
    *,
    label: str = "manual",
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    current = _now()
    unique_label = f"{label}-{current.strftime('%H%M%S')}"
    return _run_intraday_job(
        market, current.strftime("%H:%M"), unique_label,
        now=current, trigger="manual", progress_callback=progress_callback,
    )


def run_scheduled_cycle(
    market: str,
    *,
    cycle_type: str,
    label: str,
    time_str: str = "",
    catch_up: bool = False,
    scheduled_at: str = "",
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Worker endpoint used by the cycle command surface (HTTP API / CLI)."""
    current = _now()
    effective_time = time_str or current.strftime("%H:%M")
    if scheduled_at:
        scheduled = _now(datetime.fromisoformat(scheduled_at))
    else:
        scheduled = _scheduled_reference(current, effective_time)
    if cycle_type == "close":
        return _run_close_job(
            market,
            effective_time,
            catch_up=catch_up,
            now=current,
            scheduled_at=scheduled,
        )
    return _run_intraday_job(
        market,
        effective_time,
        label,
        catch_up=catch_up,
        now=current,
        scheduled_at=scheduled,
        progress_callback=progress_callback,
    )


def run_once(market: str = "cn") -> Dict[str, Any]:
    return run_investment_cycle(market, label="cli-once")
