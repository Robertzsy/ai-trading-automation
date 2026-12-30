"""One bounded recovery for an undecided scheduled paper-research slot."""
from __future__ import annotations

import logging
import json
import re
import time
from datetime import timedelta

from engine import analysis_rounds, analysis_runs, scheduler
from engine.config import cfg
from engine.dsh_bridge import _cycle_id
from engine.portfolio import account
from engine.runtime_lock import AtomicClaim
from engine.trading import control, decision_execution

logger = logging.getLogger(__name__)
RETRY_DELAY = 30
_BLOCKED = re.compile(
    r"余额不足|额度不足|欠费|认证失败|密钥无效|紧急停止|手动停止|已暂停|禁止自动重算|"
    r"insufficient[ _-]*(?:balance|quota|funds|credits)|balance is insufficient|payment required|"
    r"invalid[ _-]*api[ _-]*key|unauthorized|forbidden|service credential|\b(?:401|402|403)\b",
    re.I,
)


def _retry_budget(market, scheduled):
    """Leave a minute before the next configured slot. Never chase a missed slot."""
    cfg.reload_if_changed()
    state = control.load_state()
    if (state.get("kill_switch") or state.get("paused") or not scheduler._auto_rounds_enabled()
            or market not in cfg.enabled_markets or cfg.trading.get("mode", "paper") != "paper"
            or cfg.autonomous.get("operation_mode", "automatic") != "automatic"):
        return 0
    now = scheduler._now()
    deadline = scheduled + timedelta(hours=1)
    for slot in [*cfg.intraday_times(market), cfg.close_time(market)]:
        if slot:
            following = scheduler._cron_trigger(market, slot).get_next_fire_time(None, scheduled + timedelta(seconds=1))
            if following:
                deadline = min(deadline, following - timedelta(minutes=1))
    return int((deadline - now).total_seconds())


def _has_submission(key):
    # A claim, rejection or an empty receipt is also evidence of submission.
    return (decision_execution._idempotency_path(key).exists()
            or key in account.load().get("execution_receipts", {}))


def _eligible(run, result):
    if (run.get("status") != "failed" or run.get("automatic_retry") or run.get("catch_up")
            or run.get("decisions") or run.get("decision_fingerprint") or run.get("audit_file")
            or result.get("status") in {"skipped", "cancelled"} or result.get("decisions")
            or result.get("audit_file") or (result.get("chair") or {}).get("decisions")):
        return False
    for row in (run, result):
        execution = row.get("execution") or {}
        if execution.get("fills") or execution.get("rejected") or execution.get("status") == "no_candidates":
            return False
    checkpoint = run.get("checkpoints", {}).get("screening", {}).get("result") or {}
    if (checkpoint.get("scored_count", 0) and checkpoint.get("research_symbols") == []
            and not (checkpoint.get("selection_version") == 4 and run.get("holding_symbols"))):
        return False
    errors = [run.get("error"), result.get("error"), result.get("stderr_tail"), result.get("report_text")]
    if any(_BLOCKED.search(str(error or "")) for error in errors):
        return False
    return not _has_submission(run["cycle_id"])


def _settle(key, result):
    """A clean CLI exit is not confirmation that the workflow saved a decision."""
    run = analysis_runs.get(key)
    if not run:
        raise RuntimeError("Scheduled analysis state is unavailable")
    if run["status"] == "running":
        if result.get("status") == "cancelled":
            run = analysis_runs.cancel(key)
        else:
            error = result.get("error") or result.get("reason") or "后台进程结束，未保存最终决策"
            run = analysis_runs.finish({"cycle_id": key, "error": error}, failed=True)
    if run["status"] == "failed" and result.get("status") == "generated" and not result.get("decisions"):
        result.update(status="error", error=run.get("error"))
    elif run["status"] in {"completed", "ready_for_execution"}:
        if run.get("decisions"):
            result["decisions"] = run["decisions"]
        if run.get("execution"):
            result["execution"] = run["execution"]
    if run.get("research_policy"):
        result["research_policy"] = run["research_policy"]
    if run.get("research_study"):
        result.update(research_study=run["research_study"], close_trial=run.get("close_trial"))
        result["checkpoints"] = {k:v for k,v in run.get("checkpoints",{}).items()
                                 if k in ("base_research","research_debate")}
    if run.get("market") == "us" and run.get("status") == "completed":
        try:
            from engine.research_paths import archive
            from engine.paths import runtime_dir
            archive(run, runtime_dir(), cfg.market_config("us").get("trading", {}))
        except Exception:
            logger.exception("Could not save price comparison for %s", key)
    return run


def run_slot(market, kind, context, run_cycle):
    key = _cycle_id(market, context)
    lease = AtomicClaim(analysis_rounds._lease_path(key), check_owner=True)
    if not lease.acquire():
        return {"status": "skipped", "reason": "cycle_in_progress"}
    result = {"status": "error", "error": "Scheduled research unavailable"}
    owned = False
    try:
        # Keep the same cycle, report, evidence, usage and submission key for both attempts.
        if analysis_runs.get(key) or _has_submission(key):
            return {"status": "skipped", "reason": "cycle_already_recorded"}
        payload = dict(cycle_id=key, market=market, label=context["label"], symbols_source="screening",
                       symbols=[], submit=bool(cfg.autonomous.get("auto_execute")),
                       output_language=context["output_language"])
        from engine.research_trial import assign
        from engine.portfolio_agent import enabled
        agent = enabled(market)
        trial = None if agent else assign(market, kind, context, cfg.trading.get("mode", "paper"))
        if agent:
            payload["expected_agents"] = 1
            payload["submit"] = kind == "intraday" and cfg.autonomous.get("auto_execute") is True
        if trial:
            payload["submit"] = False
            context = dict(context, close_trial=trial)
        analysis_runs.start_or_resume(payload, scheduled_slot=True, close_trial=trial)
        owned = True
        if market == "us" and context.get("scheduled_at") and scheduler.is_server_mode():
            from engine.atomic_write import write_text_atomic
            pending = _marker(key)
            pending.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(pending, json.dumps({"at":context["scheduled_at"].isoformat()}))
        result = run_cycle(market, kind, context)
        run = _settle(key, result)
        scheduled = context["scheduled_at"]
        if not _eligible(run, result) or _retry_budget(market, scheduled) < RETRY_DELAY + 60:
            return result

        logger.info("Scheduled round %s has no decision. Rechecking in %ds", key, RETRY_DELAY)
        time.sleep(RETRY_DELAY)
        budget = _retry_budget(market, scheduled)
        run = analysis_runs.get(key)
        if budget < 60 or not run or not _eligible(run, result):
            return result
        if run.get("submit") and cfg.autonomous.get("auto_execute") is not True:
            return result
        resumed = analysis_runs.start_or_resume(payload, retry_failed=True, automatic_retry=True)
        screening = resumed["checkpoints"].get("screening", {}).get("result") or {}
        symbols = resumed.get("symbols") or screening.get("research_symbols") or []
        retry = dict(context, retry_timeout=budget, retry_symbols=symbols, retry_submit=resumed["submit"])
        logger.info("Scheduled round %s resuming (2/2), saved stages: %s", key, list(resumed["checkpoints"]))
        result = run_cycle(market, kind, retry)
        result["automatic_retry"] = True
        _settle(key, result)
        return result
    except Exception as exc:
        logger.exception("Scheduled slot %s stopped", key)
        if context.get("close_trial"):
            result.update(research_study=context["close_trial"]["arm"], close_trial=context["close_trial"])
        if owned:
            run = analysis_runs.get(key)
            if run and run["status"] == "running":
                analysis_runs.finish({"cycle_id": key, "error": str(exc)[:500]}, failed=True)
        return {**result, "status": "error", "error": str(exc)[:500]}
    finally:
        try:
            if owned and market == "us" and scheduler.is_server_mode():
                _marker(key).unlink(missing_ok=True)
        finally:
            lease.release()


def _marker(key):
    from engine.paths import runtime_dir
    return runtime_dir() / "scheduled-pending" / (key + ".json")


def recover_pending():
    """Only a marked in-flight slot whose owner has died can claim attempt two."""
    from datetime import datetime
    from engine.trading.sessions import in_session
    from engine.server_mode import is_server_mode

    if not is_server_mode():
        return
    for file in sorted(_marker("scan").parent.glob("*.json"), reverse=True):
        key = file.stem
        if not re.fullmatch(r"\d{8}T\d{4}-us-(?:\d{4}|close)", key):
            continue
        claim = AtomicClaim(analysis_rounds._lease_path(key), check_owner=True)
        if not claim.acquire():
            continue
        try:
            if not file.exists():
                continue
            saved = json.loads(file.read_text(encoding="utf-8"))
            at = datetime.fromisoformat(saved["at"])
            label = key.split("-")[-1]
            kind = "close" if label == "close" else "intraday"
            now = scheduler._now()
            if not at.tzinfo or at > now or _cycle_id("us", {"label":label, "scheduled_at":at}) != key:
                continue
            run = analysis_runs.get(key)
            if (not run or not run.get("scheduled_slot") or run.get("automatic_retry")
                    or run.get("status") not in ("running","failed") or run.get("decisions")
                    or run.get("decision_fingerprint") or _has_submission(key)):
                file.unlink(missing_ok=True)
                continue
            if (time.time() - file.stat().st_mtime < RETRY_DELAY or
                    (run.get("status") == "running" and not analysis_runs.stale_after(run, seconds=90))):
                continue
            budget = _retry_budget("us", at)
            if (budget < 180 or (run.get("submit") and (not in_session("us", now)
                    or cfg.autonomous.get("auto_execute") is not True))):
                file.unlink(missing_ok=True)
                continue
            if run["status"] == "running":
                run = analysis_runs.finish(dict(cycle_id=key, error="Scheduled worker interrupted"), failed=True)
            if not _eligible(run, {}):
                file.unlink(missing_ok=True)
                continue
            # Same frozen study arm, paper permissions and submission key. No historical catch-up.
            resumed = analysis_runs.start_or_resume(dict(cycle_id=key, market="us", label=label,
                symbols_source="screening", symbols=[], submit=run["submit"], output_language=run["output_language"]),
                retry_failed=True, automatic_retry=True)
            file.unlink(missing_ok=True)
            screen = resumed["checkpoints"].get("screening", {}).get("result") or {}
            context = dict(label=label, scheduled_at=at, now=now, output_language=run["output_language"],
                           trigger="scheduled", retry_timeout=budget, retry_submit=run["submit"],
                           retry_symbols=resumed.get("symbols") or screen.get("research_symbols") or [],
                           close_trial=run.get("close_trial"))
            result = scheduler._run_engine_cycle("us", kind, context)
            result["automatic_retry"] = True
            _settle(key, result)
            path = scheduler._round_report_path("us", label, at)
            if not path.exists():
                scheduler._write_report(path, "US "+label, scheduler._build_report_content(result, kind),
                                        now, False, language=run["output_language"])
        except Exception:
            logger.exception("Interrupted slot reconciliation deferred for %s", key)
        finally:
            claim.release()
