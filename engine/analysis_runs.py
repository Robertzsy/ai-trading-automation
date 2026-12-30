"""Durable progress and checkpoints for DSH-native investment workflows.

The Python engine does not make AI decisions.  It only persists the state
reported by the fixed DSH workflow, so a crashed headless session can resume
from the last completed stage and the product UI can show truthful progress.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from engine import analysis_events
from engine.atomic_write import write_text_atomic
from engine.paths import runtime_dir

logger = logging.getLogger("ai-trading-automation.analysis_runs")

_lock = threading.RLock()
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_MARKETS = {"cn", "hk", "us", "etf"}
_TERMINAL = {"completed", "failed"}
#: Statuses that end a round's life. ``cancelled`` is user-initiated (the stop
#: button); ``ready_for_execution`` is terminal for ANALYSIS but may still be
#: advanced by an approved submission, so it is deliberately NOT in this set.
_TERMINAL_OR_CANCELLED = {"completed", "failed", "cancelled"}

#: Record schema version. v1 had counters only; v2 adds the stage timeline,
#: per-subagent identity and a bounded log ring. Readers must accept both.
RUN_VERSION = 2
_STAGES = ("base_research", "research_debate", "portfolio_draft", "risk_review", "final_decision")


def _restore_checkpoints(run: Dict[str, Any]) -> Dict[str, Any]:
    """Repair the run projection from authoritative, atomically saved stages.

    The stage file is committed before the progress file. A lost HTTP response
    or progress-file write must not cause completed model work to run again.
    Legacy raw archives have no commit marker and are never guessed complete.
    """
    directory = _directory() / "archive" / _cycle_id(run["cycle_id"])
    for stage in _STAGES:
        target = directory / f"{stage}.checkpoint.json"
        if not target.exists():
            continue
        record = _read(target)
        if record is None:
            raise ValueError(f"已保存的阶段检查点损坏：{stage}；禁止自动重算")
        if record.get("identity") != [run["cycle_id"], run["market"], run["started_at"]]:
            raise ValueError(f"阶段检查点不属于本轮：{stage}")
        if stage not in run.get("checkpoints", {}):
            run = update(record["checkpoint"])
    return run


def commit_checkpoint(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Atomically persist full evidence and checkpoint before acknowledging it."""
    cycle_id = _cycle_id(payload.get("cycle_id"))
    stage = str(payload.get("stage") or "")
    if stage not in _STAGES:
        raise ValueError("unknown checkpoint stage")
    archives = payload.get("archives")
    if not isinstance(archives, dict) or stage not in archives:
        raise ValueError("checkpoint requires full stage evidence")
    with _lock:
        run = _read(_path(cycle_id))
        if run is None:
            raise KeyError(f"analysis run not found: {cycle_id}")
        if run.get("status") in _TERMINAL_OR_CANCELLED:
            return copy.deepcopy(run)
        if run.get("status") == "ready_for_execution":
            return copy.deepcopy(run)
        checkpoint = {key: copy.deepcopy(value) for key, value in payload.items() if key != "archives"}
        checkpoint["event"] = "checkpoint"
        registry = checkpoint.get("evidence_registry")
        if registry is not None and (not isinstance(registry, list) or len(registry) > 5000
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in registry)):
            raise ValueError("evidence_registry 必须是最多 5000 条带 id 的证据记录")
        int(checkpoint.get("agents_started", 0) or 0)
        target = _directory() / "archive" / cycle_id / f"{stage}.checkpoint.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        record = {"identity": [cycle_id, run["market"], run["started_at"]], "checkpoint": checkpoint, "archives": archives}
        if target.exists():
            if _read(target) != record:
                raise ValueError("已完成阶段不可被不同结果覆盖")
            if run.get("checkpoints", {}).get(stage, {}).get("status") == "completed":
                return copy.deepcopy(run)
        else:
            # This single atomic file is the authoritative commit. Never swallow
            # its failure. The old archive layout is just a report projection.
            _write(target, record)
        from engine import analysis_reports
        analysis_reports.archive_stage_results(cycle_id, archives)
        return update(checkpoint)


def _directory() -> Path:
    path = runtime_dir() / "analysis_runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cycle_id(value: Any) -> str:
    cycle_id = str(value or "").strip()
    if not _ID_RE.fullmatch(cycle_id):
        raise ValueError("cycle_id 必须是 1-120 位字母、数字、点、下划线或短横线")
    return cycle_id


def _market(value: Any) -> str:
    market = str(value or "").strip().lower()
    if market not in _MARKETS:
        raise ValueError("market 必须是 cn、hk、us 或 etf")
    return market


def _path(cycle_id: str) -> Path:
    return _directory() / f"{_cycle_id(cycle_id)}.json"


def _read(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("status") in _TERMINAL_OR_CANCELLED:
        # Legacy failure records may retain live child rows. Correct the read
        # projection without rewriting user history or inventing outcomes.
        _close_interrupted_agents(payload, payload.get("completed_at") or payload.get("updated_at"))
    return payload


def _close_interrupted_agents(run: Dict[str, Any], at: Optional[str]) -> None:
    for agent in (run.get("agents") or {}).values():
        if isinstance(agent, dict) and agent.get("status") == "running":
            agent["status"] = "cancelled"
            agent["finished_at"] = at
            agent["duration_ms"] = analysis_events.ms_between(agent.get("started_at"), at) if at else None
            agent["error"] = str(run.get("error") or "轮次已结束，未收到子任务完成结果")[:2000]


def _write(path: Path, payload: Mapping[str, Any]) -> None:
    # Pollers read this exact file while workers checkpoint it, so the write has
    # to tolerate a transient share violation (unique temp name + bounded retry;
    # see engine.atomic_write).
    write_text_atomic(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
    )


def start_or_resume(payload: Mapping[str, Any], *, retry_failed: bool = False,
                    scheduled_slot: bool = False, automatic_retry: bool = False,
                    close_trial: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Create a run, or return its durable state when the id already exists.

    A workflow posting ``/api/analysis/runs/start`` may not silently reopen a
    failure. Only the round orchestrator passes ``retry_failed=True`` after it
    has acquired the cycle lease, preventing a second headless call from
    changing ``failed`` back to ``running`` while the original owner exits.
    """
    cycle_id = _cycle_id(payload.get("cycle_id"))
    market = _market(payload.get("market"))
    expected_agents = payload.get("expected_agents", 0)
    if not isinstance(expected_agents, int) or isinstance(expected_agents, bool) or expected_agents < 0:
        raise ValueError("expected_agents 必须是非负整数")
    with _lock:
        path = _path(cycle_id)
        existing = _read(path)
        if existing is None and path.exists():
            raise ValueError("Unreadable analysis run, refusing to overwrite it")
        if automatic_retry and (not retry_failed or not existing or not existing.get("scheduled_slot")
                                or existing.get("status") != "failed"
                                or existing.get("automatic_retry") or existing.get("decisions")
                                or existing.get("decision_fingerprint")):
            raise ValueError("Scheduled recovery requires a failed, undecided first attempt")
        if existing is not None:
            if payload.get("output_language") is not None and payload["output_language"] != existing.get("output_language", "zh"):
                raise ValueError("output_language cannot change when resuming an existing cycle_id")
            if existing.get("market") != market:
                raise ValueError("cycle_id 已被其他市场使用")
            if existing.get("status") == "ready_for_execution":
                # Analysis finished; only the submission step may advance it.
                return copy.deepcopy(existing)
            if existing.get("status") == "failed" and retry_failed:
                from engine.portfolio_agent import is_agent
                if is_agent(existing) and not automatic_retry:
                    raise ValueError("组合 Agent 定时轮次仅允许调度器在原时段内自动重试一次")
                if automatic_retry:
                    # Commit the one-shot claim with failed -> running, before spawning.
                    existing["automatic_retry"] = {
                        "started_at": _now(), "first_error": str(existing.get("error") or "")[:500],
                        "saved_stages": list(existing.get("checkpoints", {})),
                    }
                    analysis_events.append_log(existing, message=(
                        "Automatic retry (2/2). Resuming saved stages." if existing.get("output_language") == "en"
                        else "首次未形成决策，自动补跑（2/2），复用已保存的阶段。"))
                existing["status"] = "running"
                existing["current_stage"] = "resuming"
                existing.pop("error", None)
                # A new attempt must replace the previous failure report.
                existing.pop("report_meta", None)
                existing["completed_at"] = None
                existing["updated_at"] = _now()
                _write(path, existing)
            if existing.get("status") == "running":
                if existing.get("automatic_retry") and not retry_failed and existing.get("symbols") and (
                        "symbols" in payload and payload["symbols"] != existing["symbols"]):
                    raise ValueError("Cannot replace the original securities during a retry")
                existing = _restore_checkpoints(existing)
                if not existing.get("symbols") and payload.get("symbols"):
                    symbols = list(dict.fromkeys(str(code).strip() for code in payload["symbols"] if str(code).strip()))
                    if len(symbols) > 8:
                        raise ValueError("每轮最多研究8只标的 / At most 8 securities per research round")
                    existing["symbols"] = symbols
                    existing["screening"] = payload.get("screening", existing.get("screening"))
                    _write(path, existing)
                # The UI orchestrator creates the run before the workflow can
                # calculate its role count. Fill this initially unknown value
                # once; replayed starts must not change an established plan.
                if not existing.get("expected_agents") and expected_agents:
                    existing["expected_agents"] = expected_agents
                    if existing.get("scheduled_slot") and isinstance(payload.get("holding_symbols"), list):
                        existing["holding_symbols"] = list(dict.fromkeys(
                            str(code).strip() for code in payload["holding_symbols"] if str(code).strip()))
                    _write(path, existing)
            return copy.deepcopy(existing)
        symbols = []
        for item in payload.get("symbols", []) if isinstance(payload.get("symbols"), list) else []:
            symbol = str(item).strip()
            if symbol and symbol not in symbols:
                symbols.append(symbol)
        if len(symbols) > 8:
            raise ValueError("每轮最多研究8只标的 / At most 8 securities per research round")
        symbols_source = str(payload.get("symbols_source") or "").strip().lower()
        if symbols_source not in {"user", "screening", "autonomous"}:
            # Legacy records and older callers had no source; infer it from
            # the presence of explicit symbols so stored runs stay truthful.
            symbols_source = "user" if symbols else "autonomous"
        from engine.localization import output_language, TEMPLATE_VERSION
        language = payload.get("output_language", output_language())
        if language not in {"zh", "en"}:
            raise ValueError("output_language must be zh or en")
        now = _now()
        run = {
            "version": RUN_VERSION,
            **({"scheduled_slot": True} if scheduled_slot else {}),
            "output_language": language,
            "prompt_template_version": TEMPLATE_VERSION,
            "cycle_id": cycle_id,
            "market": market,
            "label": str(payload.get("label") or "analysis")[:80],
            "status": "running",
            "current_stage": "preparing",
            "symbols": symbols,
            "symbols_source": symbols_source,
            "submit": bool(payload.get("submit", False)),
            "catch_up": bool(payload.get("catch_up", False)),
            # Screening freshness captured at round start (feedback loop only).
            "screening": payload.get("screening") if isinstance(payload.get("screening"), dict) else None,
            "holding_symbols": [
                str(item).strip()
                for item in (payload.get("holding_symbols", []) if isinstance(payload.get("holding_symbols"), list) else [])
                if str(item).strip()
            ],
            "expected_agents": expected_agents,
            "started_agents": 0,
            "completed_agents": 0,
            "failed_agents": 0,
            "evidence_count": 0,
            "checkpoints": {},
            # ── v2 timeline (additive) ────────────────────────────────────
            "stages": {},
            "agents": {},
            "logs": [],
            "goal_id": str(payload.get("goal_id") or "")[:120] or None,
            "report": None,
            "warnings": [],
            "started_at": now,
            "updated_at": now,
            "completed_at": None,
        }
        study = (market == "us" and not scheduled_slot and not run["submit"]
                 and run["label"] == "role-study" and os.environ.get("ATA_RESEARCH_STUDY") == "roles-v2")
        if run["label"] == "role-study" and not study:
            raise ValueError("对照研究仅允许在已启用的独立测试环境中手动运行")
        if study:
            run["research_study"] = "roles-v2"
        if close_trial is not None:
            from engine.research_trial import ARMS
            if (market != "us" or not scheduled_slot or run["submit"] or run["label"] != "close"
                    or close_trial.get("arm") not in ARMS):
                raise ValueError("Only a non-submitting US close can join the trial")
            run["research_study"] = close_trial["arm"]
            run["close_trial"] = dict(close_trial)
        if (scheduled_slot or study) and market == "us":
            from engine.config import cfg
            from engine.investment.mandate import get_mandate, round_policy
            selected = get_mandate()
            run["research_policy"] = round_policy(market, cfg, selected)
            run["research_policy"]["role_template"] = run.get("research_study", "consensus-watch-v1")
            from engine.server_mode import is_server_mode
            from engine import portfolio_agent
            if scheduled_slot and not run.get("research_study") and portfolio_agent.enabled(market):
                run["research_policy"]["role_template"] = portfolio_agent.VERSION
                run["research_policy"]["entry_policy"] = portfolio_agent.VERSION
                if run["label"] == "close":
                    run["submit"] = False
            elif (scheduled_slot and run["submit"] and run["label"] != "close" and not run.get("research_study")
                    and is_server_mode() and cfg.trading.get("mode") == "paper"):
                from engine.strategy_lab.live import VERSION
                run["research_policy"]["entry_policy"] = VERSION
            if run.get("research_study") == "roles-v2":
                # Freeze the protocol at admission. Existing checkpoints keep their original schema.
                # Opt in on admission only. Do not reinterpret v3 ballots after a restart.
                opportunity = (os.environ.get("ATA_OPPORTUNITY_STUDY") == "1"
                               and cfg.trading.get("mode") == "paper" and not run["submit"])
                run["research_policy"]["plan_version"] = "opportunity-v4" if opportunity else "plans-v3"
                if opportunity:
                    # Separate evidence-neutral scoring from prior study results.
                    run["research_policy"]["plan_revision"] = 4
                    us = cfg.market_config("us")
                    run["research_policy"]["limits"]["max_position_count"] = us.get("risk", {}).get("max_position_count")
                    costs = us.get("trading", {})
                    if (costs.get("slippage") != .001 or costs.get("commission_rate", 0)
                            or costs.get("stamp_tax", 0) or costs.get("price_decimals",2) != 2
                            or costs.get("lot_size",1) != 1):
                        raise ValueError("Opportunity trial requires the frozen US paper cost model")
                if opportunity and close_trial:
                    from engine.research_paths import due_rechecks
                    run["research_policy"]["rechecks"] = due_rechecks(runtime_dir(), datetime.now(timezone.utc))
                if close_trial:
                    # Split the existing treatment slots without scheduling more work.
                    from datetime import date
                    weekday = date.fromisoformat(close_trial["day"]).weekday()
                    run["research_policy"]["plan_examples"] = bool((weekday // 2 + close_trial["week"] // 2 + 1) % 2)
            run["round_mandate"] = selected
        _write(path, run)
        return copy.deepcopy(run)


def set_selection(cycle_id: str, screening: Mapping[str, Any]) -> Dict[str, Any]:
    """Persist a prepared shortlist before a headless worker is launched."""
    with _lock:
        path = _path(cycle_id)
        run = _read(path)
        if run is None:
            raise KeyError(cycle_id)
        if run.get("status") != "running":
            return copy.deepcopy(run)
        symbols = list(screening.get("research_symbols", screening.get("selected_symbols", [])))
        from engine.portfolio_agent import is_agent
        if is_agent(run):
            held = list(screening["holding_symbols"])
            if not set(held).issubset(symbols) or len(set(symbols) - set(held)) > 8:
                raise ValueError("Invalid portfolio agent selection")
            run["holding_symbols"] = held
        elif not symbols or len(symbols) > 8:
            raise ValueError("选股需要1—8只有效标的 / Screening must select 1–8 securities")
        run.update(symbols=symbols, screening=dict(screening), updated_at=_now())
        _write(path, run)
        return copy.deepcopy(run)


def update(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Update live counters or persist one completed stage checkpoint.

    v1 semantics are preserved exactly (the three counters and ``checkpoints``);
    v2 additionally records the stage timeline so the product UI can show how
    long each stage took. Stage timing is derived here — server side — so a
    caller that omits timestamps still produces a truthful timeline.
    """
    cycle_id = _cycle_id(payload.get("cycle_id"))
    with _lock:
        path = _path(cycle_id)
        run = _read(path)
        if run is None:
            raise KeyError(f"analysis run not found: {cycle_id}")
        if run.get("status") in _TERMINAL_OR_CANCELLED:
            return copy.deepcopy(run)
        analysis_events.ensure_shape(run)
        if run.get("status") == "ready_for_execution":
            # Analysis is already committed. Lost acknowledgements and late
            # workers cannot reopen stages or replace approved content.
            if payload.get("event") == "execution_ready" and payload.get("decisions", []) != run.get("decisions", []):
                raise ValueError("已完成分析的最终决策不可被不同结果覆盖")
            return copy.deepcopy(run)
        stage = str(payload.get("stage") or run.get("current_stage") or "running").strip()[:80]
        event = str(payload.get("event") or "checkpoint").strip().lower()
        run["current_stage"] = stage
        now = _now()
        stages: Dict[str, Any] = run["stages"]
        stage_state = stages.get(stage)
        if not isinstance(stage_state, dict):
            stage_state = {
                "status": "running", "started_at": now, "finished_at": None,
                "duration_ms": None, "agents_total": 0, "agents_done": 0,
                "agents_failed": 0, "result_digest": None,
            }
            stages[stage] = stage_state
        if not stage_state.get("started_at"):
            stage_state["started_at"] = now
        if event == "execution_ready":
            # The fixed workflow has persisted its final decisions: analysis is
            # done, trading is now possible (autonomous submit=true) or
            # pending user approval (manual). The engine computes the decision
            # fingerprint here so the later submission can verify "exactly
            # these decisions" with the same canonicalization.
            from engine.trading.decision_execution import decision_fingerprint

            decisions = payload.get("decisions")
            run["status"] = "ready_for_execution"
            run["current_stage"] = "ready_for_execution"
            run["decisions"] = decisions if isinstance(decisions, list) else []
            warnings = payload.get("warnings")
            if isinstance(warnings, list):
                run["warnings"] = [str(item)[:500] for item in warnings[:50]]
            run["decision_fingerprint"] = decision_fingerprint(run.get("market", ""), run.get("decisions", []))
            checkpoints = run.setdefault("checkpoints", {})
            checkpoints[stage] = {
                "status": "completed",
                "completed_at": now,
                "agents_started": int(payload.get("agents_started", 0) or 0),
                "result": payload.get("result"),
                **({"research_format": "research-brief-v1"} if payload.get("research_format") == "research-brief-v1" else {}),
                **({"research_thinking": "fast-news-technical-v1"} if payload.get("research_thinking") == "fast-news-technical-v1" else {}),
            }
            _end_stage(stage_state, "completed", now, payload.get("result"))
            if run.get("research_study"):
                # The study finishes without ever passing through a submittable state.
                run["status"] = run["current_stage"] = "completed"
                run["completed_at"] = now
                run["execution"] = {"status": "study_only", "fills": []}
                run.pop("decision_fingerprint", None)
        elif event == "agent_start":
            run["started_agents"] = int(run.get("started_agents", 0)) + 1
        elif event == "agent_end":
            outcome = str(payload.get("outcome") or "completed").lower()
            if outcome == "completed":
                run["completed_agents"] = int(run.get("completed_agents", 0)) + 1
                stage_state["agents_done"] = int(stage_state.get("agents_done", 0) or 0) + 1
            else:
                run["failed_agents"] = int(run.get("failed_agents", 0)) + 1
                stage_state["agents_failed"] = int(stage_state.get("agents_failed", 0) or 0) + 1
        elif event == "checkpoint":
            result = payload.get("result")
            registry = payload.get("evidence_registry")
            if registry is not None and (
                not isinstance(registry, list)
                or len(registry) > 5000
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in registry)
            ):
                raise ValueError("evidence_registry 必须是最多 5000 条带 id 的证据记录")
            checkpoints = run.setdefault("checkpoints", {})
            checkpoints[stage] = {
                "status": "completed",
                "completed_at": now,
                "agents_started": int(payload.get("agents_started", 0) or 0),
                "result": result,
                **({"evidence_registry": copy.deepcopy(registry)} if registry is not None else {}),
                **({"tool_policy": copy.deepcopy(payload["tool_policy"])} if isinstance(payload.get("tool_policy"), dict) else {}),
                **({"research_format": "research-brief-v1"} if payload.get("research_format") == "research-brief-v1" else {}),
                **({"research_thinking": "fast-news-technical-v1"} if payload.get("research_thinking") == "fast-news-technical-v1" else {}),
            }
            evidence_count = payload.get("evidence_count")
            if isinstance(evidence_count, int) and not isinstance(evidence_count, bool) and evidence_count >= 0:
                run["evidence_count"] = max(int(run.get("evidence_count", 0)), evidence_count)
            _end_stage(stage_state, "completed", now, result)
        elif event == "stage_start":
            stage_state["status"] = "running"
            total, done = payload.get("progress_total"), payload.get("progress_done")
            if isinstance(total, int) and isinstance(done, int) and 0 <= done <= total:
                stage_state.update(progress_total=total, progress_done=done)
        else:
            raise ValueError("event 必须是 stage_start、agent_start、agent_end 或 checkpoint")
        run["updated_at"] = now
        _write(path, run)
        return copy.deepcopy(run)


def _end_stage(stage_state: Dict[str, Any], status: str, at: str, result: Any = None) -> None:
    """Close a stage with a measured duration and an honest result digest."""
    stage_state["status"] = status
    stage_state["finished_at"] = at
    started = stage_state.get("started_at")
    if isinstance(started, str):
        measured = analysis_events.ms_between(started, at)
        if measured is not None:
            stage_state["duration_ms"] = measured
    digest = analysis_events.digest_from_result(result)
    if digest is not None:
        stage_state["result_digest"] = digest


def apply_event(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Fold one fine-grained event (subagent identity / log / stage) into a run.

    Used by ``POST /api/analysis/runs/events``.  Kept separate from ``update()``
    on purpose: ``update()`` carries checkpoint semantics and is intentionally
    inert on terminal runs, whereas late-arriving subagent events must still be
    recorded so a finished round's timeline is complete.
    """
    cycle_id = _cycle_id(payload.get("cycle_id"))
    with _lock:
        path = _path(cycle_id)
        run = _read(path)
        if run is None:
            raise KeyError(f"analysis run not found: {cycle_id}")
        if payload.get("event") == "model_usage":
            from engine.analysis_usage import normalize_request, summarize
            ledger_path = path.parent / "usage" / path.name
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            ledger = _read(ledger_path) or {"requests": {}}
            row = normalize_request(payload.get("request") or {})
            ledger["requests"][row["request_id"]] = row
            _write(ledger_path, ledger)
            telemetry = run.get("model_usage", {}).get("telemetry")
            run["model_usage"] = summarize(ledger["requests"])
            if telemetry is not None:
                run["model_usage"]["telemetry"] = telemetry
            run["updated_at"] = _now()
            _write(path, run)
            return copy.deepcopy(run)
        if payload.get("event") == "model_usage_status":
            from engine.analysis_usage import summarize
            value = payload.get("telemetry") or {}
            if not isinstance(value, Mapping):
                raise ValueError("telemetry must be an object")
            telemetry = {key: max(0, int(value.get(key) or 0)) for key in ("pending_usage_events", "unattributed_requests")}
            telemetry.update(attribution_scope="process", request_coverage="observed_requests")
            run.setdefault("model_usage", summarize({}))["telemetry"] = telemetry
            run["updated_at"] = _now()
            _write(path, run)
            return copy.deepcopy(run)
        if run.get("status") == "cancelled":
            return copy.deepcopy(run)
        analysis_events.ensure_shape(run)
        analysis_events.apply_event(run, payload)
        run["updated_at"] = _now()
        _write(path, run)
        return copy.deepcopy(run)


def cancel(cycle_id: str, *, reason: str = "") -> Dict[str, Any]:
    """Mark a round cancelled by the user.

    Analysis-only, so there is nothing to roll back: no order was ever placed
    (web rounds force ``submit=False``).  The worker observes the status change
    and stops; the cycle lease is released by the worker's ``finally``.
    """
    normalized = _cycle_id(cycle_id)
    with _lock:
        path = _path(normalized)
        run = _read(path)
        if run is None:
            raise KeyError(f"analysis run not found: {normalized}")
        status = str(run.get("status", ""))
        if status in _TERMINAL_OR_CANCELLED:
            return copy.deepcopy(run)
        now = _now()
        run["status"] = "cancelled"
        run["current_stage"] = "cancelled"
        run["cancelled_at"] = now
        run["updated_at"] = now
        run["completed_at"] = now
        run["error"] = str(reason or "用户手动停止分析")[:2000]
        analysis_events.ensure_shape(run)
        for stage_state in (run.get("stages") or {}).values():
            if isinstance(stage_state, dict) and stage_state.get("status") == "running":
                _end_stage(stage_state, "cancelled", now)
        # Late child-end events are ignored for cancelled rounds, so close the
        # live rows here rather than leaving the timeline showing running work.
        _close_interrupted_agents(run, now)
        analysis_events.append_log(
            run, message=str(reason or "用户手动停止分析"), level="warn", at=now,
        )
        _write(path, run)
        return copy.deepcopy(run)


def is_cancelled(cycle_id: str) -> bool:
    """Cheap check used by the round worker between stages."""
    try:
        run = get(cycle_id)
    except (KeyError, ValueError):
        return False
    return bool(run) and run.get("status") == "cancelled"


def record_quote_block(cycle_id: str, missing_symbols: Sequence[str]) -> None:
    """Record a pre-broker quote failure without invalidating the saved decisions."""
    with _lock:
        path = _path(cycle_id)
        run = _read(path)
        if run is None or run.get("status") != "ready_for_execution":
            return
        run["execution"] = {
            "status": "blocked",
            "reason_code": "MISSING_EXECUTION_QUOTES",
            "missing_symbols": list(missing_symbols),
            "fills": [],
        }
        _write(path, run)


def set_report_meta(cycle_id: str, descriptor: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Attach the per-round report descriptor to a run (idempotent).

    The report is generated once, after the round reaches a terminal state, so
    this deliberately does not touch status/stage fields.
    """
    normalized = _cycle_id(cycle_id)
    with _lock:
        path = _path(normalized)
        run = _read(path)
        if run is None:
            return None
        if run.get("report_meta"):
            return copy.deepcopy(run)
        run["report_meta"] = dict(descriptor or {})
        run["updated_at"] = _now()
        _write(path, run)
        return copy.deepcopy(run)


def finish(payload: Mapping[str, Any], *, failed: bool = False) -> Dict[str, Any]:
    cycle_id = _cycle_id(payload.get("cycle_id"))
    with _lock:
        path = _path(cycle_id)
        run = _read(path)
        if run is None:
            raise KeyError(f"analysis run not found: {cycle_id}")
        if str(run.get("status")) in {"cancelled", "completed"} or (failed and run.get("status") == "ready_for_execution"):
            # A cancelled round is already terminal; a late worker must not
            # resurrect it into completed/failed.
            return copy.deepcopy(run)
        analysis_events.ensure_shape(run)
        now = _now()
        run["status"] = "failed" if failed else "completed"
        run["current_stage"] = "failed" if failed else "completed"
        if failed:
            run["error"] = str(payload.get("error") or "analysis workflow failed")[:2000]
            analysis_events.append_log(
                run, message=run["error"], level="error", at=now,
            )
        else:
            # ``report`` keeps its v1 meaning (a path string) for compatibility;
            # the v2 structured descriptor lives in ``report_meta``.
            for key in ("decisions", "execution", "report", "audit_file"):
                if key in payload:
                    # The broker represents WATCH as HOLD and drops the trigger,
                    # rationale and exit review. Keep the fingerprinted research.
                    if key == "decisions" and run.get("decision_fingerprint") and run.get("decisions"):
                        continue
                    run[key] = payload[key]
        warnings = payload.get("warnings")
        if isinstance(warnings, list):
            run["warnings"] = [str(item)[:500] for item in warnings[:50]]
        final_status = "failed" if failed else "completed"
        for stage_state in (run.get("stages") or {}).values():
            if isinstance(stage_state, dict) and stage_state.get("status") == "running":
                _end_stage(
                    stage_state,
                    final_status,
                    now,
                )
        run["updated_at"] = now
        run["completed_at"] = now
        _close_interrupted_agents(run, now)
        _write(path, run)
        # Every terminal transition (worker fallback, startup recovery, headless
        # error) lands here; persist the feedback observation at the same point
        # so the loop does not depend on one particular caller.
        try:
            from engine import feedback

            if not run.get("research_study"):
                feedback.write_round_feedback(run)
        except Exception:  # noqa: BLE001 - feedback is auxiliary
            logger.exception("round feedback write failed for %s", cycle_id)
        return copy.deepcopy(run)


def get(cycle_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        payload = _read(_path(cycle_id))
        return copy.deepcopy(payload) if payload is not None else None


def _summary_row(run):
    fields = ("cycle_id", "market", "label", "symbols", "status", "current_stage", "output_language",
              "started_at", "updated_at", "completed_at", "submit", "symbols_source", "expected_agents", "scheduled_slot", "research_study",
              "started_agents", "completed_agents", "failed_agents", "evidence_count", "error", "automatic_retry")
    return {key: run[key] for key in fields if key in run}


def list_runs(*, market: str = "", limit: int = 20, summary: bool = False) -> list[Dict[str, Any]]:
    normalized_market = _market(market) if market else ""
    limit = max(1, min(100, int(limit)))
    with _lock:
        rows = []
        for path in _directory().glob("*.json"):
            payload = _read(path)
            if payload is None or (normalized_market and payload.get("market") != normalized_market):
                continue
            rows.append(_summary_row(payload) if summary else payload)
            # Do not retain every full historical report for a three-round memory query.
            if len(rows) > 2 * limit:
                rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
                del rows[limit:]
        rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return copy.deepcopy(rows[:limit])


def latest(*, market: str = "") -> Optional[Dict[str, Any]]:
    rows = list_runs(market=market, limit=1)
    return rows[0] if rows else None


def stale_after(run: Mapping[str, Any], *, seconds: int = 1800) -> bool:
    """Whether a running run is likely orphaned (no update for `seconds`).

    Used by the async round service to decide between "the round is still
    alive elsewhere" and "the worker died and a retry may resume it".
    """
    if str(run.get("status", "")) != "running":
        return False
    updated = str(run.get("updated_at") or "")
    if not updated:
        return False
    try:
        stamp = datetime.fromisoformat(updated)
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() > seconds
