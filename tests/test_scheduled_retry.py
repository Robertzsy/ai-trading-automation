from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import subprocess

import pytest

from engine import analysis_runs, analysis_rounds, dsh_bridge, paths, scheduled_retry as retry, scheduler


@pytest.fixture
def slot(monkeypatch, tmp_path):
    monkeypatch.setenv("ATA_SERVER_MODE", "1")
    monkeypatch.setattr(paths, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(analysis_runs, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(retry.decision_execution, "IDEMPOTENCY_DIR", tmp_path / "claims")
    monkeypatch.setattr(retry.account, "load", lambda: {})
    monkeypatch.setattr(retry.control, "load_state", lambda: {})
    monkeypatch.setattr(retry.cfg, "reload_if_changed", lambda: False)
    monkeypatch.setitem(retry.cfg.raw, "markets", {"enable": ["us"]})
    monkeypatch.setitem(retry.cfg.raw, "autonomous", {"enabled": True, "auto_execute": True})
    monkeypatch.setitem(retry.cfg.raw, "trading", {"mode": "paper"})
    monkeypatch.setitem(retry.cfg.raw, "schedule", {"timezone": "Asia/Shanghai",
                        "intraday_rounds": {"us": ["21:35", "23:30", "01:30"]},
                        "close_rounds": {"us": "04:10"}})
    start = datetime(2026, 12, 14, 22, 35, tzinfo=ZoneInfo("Asia/Shanghai"))
    ctx = dict(label="2235", scheduled_at=start, output_language="zh")
    state = SimpleNamespace(ctx=ctx, key=dsh_bridge._cycle_id("us", ctx),
                            now=start + timedelta(minutes=30), calls=[])
    monkeypatch.setattr(scheduler, "_now", lambda value=None: value or state.now)
    def delay(seconds):
        state.now += timedelta(seconds=seconds)
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=delay))
    def execute(fn):
        def runner(market, kind, context):
            state.calls.append(context)
            return fn()
        return retry.run_slot("us", "intraday", ctx, runner)
    state.execute = execute
    return state


def test_real_bridge_restores_symbols_and_only_one_report(monkeypatch, tmp_path, slot):
    cli = tmp_path / "app/node_modules/@deepseek-ai/dsh/lib/bin.js"
    cli.parent.mkdir(parents=True)
    cli.touch()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setattr(dsh_bridge, "_resolve_dsh_home", lambda app: "")
    monkeypatch.setattr(dsh_bridge, "_latest_audit_since", lambda *args: None)
    def headless(command, **kw):
        assert kw["cycle_id"] == slot.key == kw["env"]["INVESTMENT_CYCLE_ID"]
        slot.calls.append(command[-1])
        if len(slot.calls) == 1:
            analysis_runs.start_or_resume(dict(cycle_id=slot.key, market="us", symbols=["AAPL"]))
            analysis_runs.update(dict(cycle_id=slot.key, stage="base_research", result=["saved"]))
            analysis_runs.finish(dict(cycle_id=slot.key, error="risk role timed out"), failed=True)
        else:
            assert 'symbols=["AAPL"]' in command[-1] and "submit=true" in command[-1]
            assert kw["timeout"] == 1410
            with pytest.raises(ValueError):
                analysis_runs.start_or_resume(dict(cycle_id=slot.key, market="us", symbols=["TSLA"]))
            run = analysis_runs.start_or_resume(dict(cycle_id=slot.key, market="us", symbols=["AAPL"]))
            assert run["checkpoints"]["base_research"]["result"] == ["saved"]
            analysis_runs.finish(dict(cycle_id=slot.key, decisions=[{"symbol":"AAPL", "action":"WATCH"}]))
        return subprocess.CompletedProcess(command, 0, stdout=b"summary", stderr=b"")
    monkeypatch.setattr(dsh_bridge, "run_headless", headless)
    runner = dsh_bridge.DshBridgeRunner(app_dir=tmp_path / "app", node="node", timeout_seconds=1800)
    monkeypatch.setattr(scheduler, "_cycle_runner", runner)
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(scheduler, "_account_context", lambda market: {})
    monkeypatch.setattr(scheduler, "_latest_macro_excerpt", lambda: "")
    deliveries = []
    monkeypatch.setattr(scheduler, "_deliver_completed_report", lambda *a, **k: deliveries.append(a))
    monkeypatch.setattr(scheduler, "_record_reflection", lambda *a: {})
    job = scheduler._build_intraday_job("us", "21:35", "2135")
    job()
    job()
    assert len(deliveries) == 1 and len(slot.calls) == 2
    assert "2/2" in deliveries[0][2]
    run = analysis_runs.get(slot.key)
    assert run["status"] == "completed"
    assert run["automatic_retry"]["first_error"] == "risk role timed out"
    assert not analysis_rounds._lease_path(slot.key).exists()


@pytest.mark.parametrize("error", ["DSH rc=-9", "timeout", "研究辩论缺少结果", None])
def test_two_attempts_max_even_after_repeat_callback(slot, error):
    def fail():
        return {"status": "error", "error": error} if error else {"status": "generated"}
    assert slot.execute(fail)["status"] == "error"
    assert slot.execute(fail)["status"] == "skipped"
    assert len(slot.calls) == 2 and slot.calls[1]["retry_symbols"] == []
    assert analysis_runs.get(slot.key)["status"] == "failed"
    with pytest.raises(ValueError):
        analysis_runs.start_or_resume(dict(cycle_id=slot.key, market="us"), retry_failed=True, automatic_retry=True)


@pytest.mark.parametrize("case", ["WATCH", "HOLD", "no_candidates", "paused", "killed", "off", "cancelled",
                                  "ready", "receipt", "claim", "late", "余额不足", "HTTP 402", "insufficient balance"])
def test_no_second_call(slot, monkeypatch, case):
    def once():
        payload = dict(cycle_id=slot.key)
        if case in ("WATCH", "HOLD"):
            analysis_runs.finish(dict(payload, decisions=[{"symbol":"AAPL", "action":case}]))
        elif case == "no_candidates":
            analysis_runs.finish(dict(payload, decisions=[], execution={"status":case}))
        elif case == "ready":
            analysis_runs.update(dict(payload, stage="final_decision", event="execution_ready", decisions=[]))
        elif case == "cancelled":
            analysis_runs.cancel(slot.key)
        elif case in ("paused", "killed"):
            monkeypatch.setattr(retry.control, "load_state", lambda: {"paused":case=="paused","kill_switch":case=="killed"})
        elif case == "off":
            monkeypatch.setitem(retry.cfg.raw["markets"], "enable", [])
        elif case == "receipt":
            monkeypatch.setattr(retry.account, "load", lambda: {"execution_receipts":{slot.key:{}}})
        elif case == "claim":
            retry.decision_execution._write_idempotency(slot.key, {"status":"in_progress"})
        elif case == "late":
            slot.now = slot.ctx["scheduled_at"] + timedelta(minutes=54)
        return {"status":"error", "error":case}
    slot.execute(once)
    assert len(slot.calls) == 1


def test_pause_during_backoff(monkeypatch, slot):
    def pause(_):
        monkeypatch.setattr(retry.control, "load_state", lambda: {"paused": True})
    monkeypatch.setattr(retry.time, "sleep", pause)
    slot.execute(lambda: {"status":"error", "error":"timeout"})
    assert len(slot.calls) == 1
    assert not analysis_runs.get(slot.key).get("automatic_retry")


def test_only_cloud_scheduled_jobs_participate(monkeypatch, slot):
    monkeypatch.setattr(scheduler, "_run_engine_cycle", lambda *args: slot.calls.append(args) or {"status":"error"})
    for context, scheduled in [(slot.ctx, False), (dict(slot.ctx, trigger="manual"), True),
                               (dict(slot.ctx, catch_up=True), True)]:
        scheduler._run_slot("us", "intraday", context, scheduled)
    monkeypatch.delenv("ATA_SERVER_MODE")
    scheduler._run_slot("us", "close", slot.ctx, True)
    assert len(slot.calls) == 4 and not analysis_runs.get(slot.key)


def test_close_slot_retries_without_enabling_execution(monkeypatch, slot):
    monkeypatch.setitem(retry.cfg.raw["autonomous"], "auto_execute", False)
    slot.now = datetime(2026, 12, 15, 5, 10, tzinfo=slot.now.tzinfo)
    ctx = dict(slot.ctx, scheduled_at=slot.now, label="close")
    key = dsh_bridge._cycle_id("us", ctx)
    def worker(market, kind, context):
        slot.calls.append(context)
        assert kind == "close"
        if len(slot.calls) == 1:
            analysis_runs.update(dict(cycle_id=key, stage="screening", result={"research_symbols":["MSFT"]}))
            return {"status":"error", "error":"rc=-9"}
        assert context["retry_symbols"] == ["MSFT"] and not context["retry_submit"]
        analysis_runs.finish(dict(cycle_id=key, decisions=[{"symbol":"MSFT", "action":"HOLD"}]))
        return {"status":"generated"}
    result = retry.run_slot("us", "close", ctx, worker)
    assert result["automatic_retry"] and result["decisions"][0]["action"] == "HOLD"
    assert len(slot.calls) == 2

@pytest.mark.parametrize("case", ["orphan", "receipt", "expired", "cancelled"])
def test_restart_recovers_only_eligible_orphan_once(tmp_path, monkeypatch, slot, case):
    import json
    import time
    monkeypatch.setattr(retry, "time", time)
    monkeypatch.setattr(analysis_runs, "stale_after", lambda *a,**k:True)
    monkeypatch.setattr(scheduler,"REPORT_DIR",tmp_path/"reports")
    monkeypatch.setattr(scheduler,"_build_report_content",lambda *a:"fixture")
    monkeypatch.setattr(scheduler,"_write_report",lambda *a, **kw:None)
    analysis_runs.start_or_resume(dict(cycle_id=slot.key,market="us",symbols=["ABC"],
                                      label="2235",submit=True,output_language="zh"),scheduled_slot=True)
    if case=="receipt":
        monkeypatch.setattr(retry.account,"load",lambda:{"execution_receipts":{slot.key:{}}})
    elif case=="expired":
        slot.now+=timedelta(hours=2)
    elif case=="cancelled":
        analysis_runs.cancel(slot.key)
    p=retry._marker(slot.key)
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(json.dumps(dict(at=slot.ctx["scheduled_at"].isoformat())))
    monkeypatch.setattr(retry,"RETRY_DELAY",0)
    def runner(market,kind,context):
        slot.calls.append(context)
        return {"status":"error","error":"second failed"}
    monkeypatch.setattr(scheduler,"_run_engine_cycle",runner)
    retry.recover_pending()
    retry.recover_pending()
    assert len(slot.calls)==int(case=="orphan")
    assert not p.exists()
    if slot.calls:
        assert slot.calls[0]["retry_symbols"]==["ABC"]
        assert analysis_runs.get(slot.key)["automatic_retry"]
