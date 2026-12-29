"""Macro storage, scheduler triggers and cycle-report regressions (2.0 engine).

The AI decision layer moved to the DSH app; these tests cover the engine-side
scheduler lifecycle with a fake cycle runner registered through
``scheduler.set_cycle_runner``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from engine import macro, scheduler


@pytest.fixture(autouse=True)
def in_memory_settings(monkeypatch):
    # These tests patch cfg.raw; disk refresh is covered with two AppConfig
    # instances in test_daily_screening instead.
    monkeypatch.setattr(scheduler.cfg, "reload_if_changed", lambda: False)


def test_macro_report_syncs_into_standalone_runtime(monkeypatch, tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    (source / "daily").mkdir(parents=True)
    (source / "news").mkdir(parents=True)
    (source / "daily" / "2026-08-10.md").write_text("# macro", encoding="utf-8")
    (source / "news" / "2026-08-10.json").write_text('{"news": []}', encoding="utf-8")
    monkeypatch.setattr(macro, "_external_macro_roots", lambda: [source])

    result = macro.sync_external_report("2026-08-10", target)

    assert result and result["status"] == "synced"
    assert (target / "daily" / "2026-08-10.md").read_text(encoding="utf-8") == "# macro"
    assert (target / "news" / "2026-08-10.json").exists()
    assert "2026-08-10" in (target / "marks.json").read_text(encoding="utf-8")


def test_json_only_macro_source_is_not_marked_complete(monkeypatch, tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    (source / "news").mkdir(parents=True)
    (source / "news" / "2026-08-10.json").write_text('{"news": []}', encoding="utf-8")
    monkeypatch.setattr(macro, "_external_macro_roots", lambda: [source])

    assert macro.sync_external_report("2026-08-10", target) is None
    assert (target / "news" / "2026-08-10.json").exists()
    assert not (target / "daily" / "2026-08-10.md").exists()
    assert not (target / "marks.json").exists()


def test_macro_empty_runtime_creates_directories_and_passes_reference_date(monkeypatch, tmp_path):
    monkeypatch.setattr(macro, "_external_macro_roots", lambda: [])
    monkeypatch.setattr(macro.shutil, "which", lambda name: "/usr/bin/node")

    def fake_run(command, **kwargs):
        assert command[-2:] == ["--date", "2026-08-11"]
        for directory in ("news", "daily", "weekly", "monthly", "yearly"):
            assert (tmp_path / directory).is_dir()
        (tmp_path / "daily" / "2026-08-10.md").write_text("# generated", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(macro.subprocess, "run", fake_run)
    result = macro.run_daily(
        force=True,
        now=datetime(2026, 8, 11, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        data_root=tmp_path,
    )
    assert result["status"] == "generated"
    assert (tmp_path / "daily" / "2026-08-10.md").exists()


def test_bundled_macro_scripts_write_runtime_macro_by_default():
    root = Path(__file__).resolve().parents[1]
    collect = (root / "scripts" / "macro-environment" / "collect.js").read_text(encoding="utf-8")
    report = (root / "scripts" / "macro-environment" / "report.js").read_text(encoding="utf-8")
    run = (root / "scripts" / "macro-environment" / "run.js").read_text(encoding="utf-8")
    assert "process.env.MACRO_DATA_DIR" in collect
    assert "process.env.MACRO_DATA_DIR" in report
    assert "runtime', 'macro" in collect
    assert "runtime', 'macro" in report
    assert "--date" in run
    assert "execFileSync" in run


def test_macro_refresh_publishes_each_run_and_keeps_last_success_on_failure(monkeypatch, tmp_path):
    from engine.screening.daily_signals import load_daily

    titles = iter(["第一份当天新闻", "第二份当天新闻"])
    original_quotes = [{"code": "HSI", "price": 26000, "quote_time": 1786503600}]

    def generate(root, mode, as_of, *, timezone_name):
        assert mode == "--as-of" and timezone_name == "Asia/Shanghai"
        at = datetime.fromisoformat(as_of)
        day = at.date().isoformat()
        title = next(titles)
        previous = root / "previous-index-quotes.json"
        if title == "第二份当天新闻":
            assert json.loads(previous.read_text(encoding="utf-8")) == original_quotes
        (root / "news").mkdir()
        (root / "daily").mkdir()
        (root / "news" / f"{day}.json").write_text(json.dumps({
            "as_of": as_of,
            "window": {"endDate": day, "end": int(at.timestamp())},
            "news": [{"title": title, "time": int(at.timestamp())}],
            "market_data": {"indices": original_quotes if title == "第一份当天新闻" else []},
        }), encoding="utf-8")
        macro.report_path(day, root).write_text(title, encoding="utf-8")

    monkeypatch.setattr(macro, "_generate", generate)
    first = macro.run_refresh(data_root=tmp_path)
    second = macro.run_refresh(data_root=tmp_path)
    first_at = datetime.fromisoformat(first["available_at"]).astimezone(ZoneInfo("Asia/Shanghai"))
    assert first["report"] != second["report"]
    assert macro.latest_brief(data_root=tmp_path, cutoff=first_at)["content"] == "第一份当天新闻"
    assert macro.latest_brief(data_root=tmp_path)["content"] == "第二份当天新闻"
    assert load_daily(first_at, tmp_path / "news")["events"][0]["summary"] == "第一份当天新闻"

    def fail(root, *args, **kwargs):
        previous = root / "previous-index-quotes.json"
        assert json.loads(previous.read_text(encoding="utf-8")) == original_quotes
        raise RuntimeError("fixture provider unavailable")

    monkeypatch.setattr(macro, "_generate", fail)
    with pytest.raises(RuntimeError, match="fixture provider unavailable"):
        macro.run_refresh(data_root=tmp_path)
    assert macro.latest_brief(data_root=tmp_path)["content"] == "第二份当天新闻"
    assert len(list((tmp_path / "intraday").glob("*.json"))) == 2


def test_macro_cutoff_uses_market_date_across_beijing_midnight(monkeypatch, tmp_path):
    from engine.desk.data import canonical_macro

    monkeypatch.setattr(macro, "DATA_ROOT", tmp_path)
    directory = tmp_path / "intraday"
    directory.mkdir()
    (directory / "20261202T163000000000Z.json").write_text(json.dumps({
        "window": {"endDate": "2026-12-03"}, "as_of": "2026-12-02T16:29:00Z",
        "available_at": "2026-12-02T16:30:00Z", "content": "US midday briefing",
    }), encoding="utf-8")
    ny = ZoneInfo("America/New_York")
    early = canonical_macro("2026-12-02", market="us", cutoff=datetime(2026, 12, 2, 11, 29, tzinfo=ny))
    ready = canonical_macro("2026-12-02", market="us", cutoff=datetime(2026, 12, 2, 11, 31, tzinfo=ny))
    assert early["date"] is None
    assert ready["date"] == "2026-12-02" and ready["content"] == "US midday briefing"


def test_startup_catch_up_finds_missed_cn_rounds(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path)
    now = datetime(2026, 8, 11, 13, 28, tzinfo=ZoneInfo("Asia/Shanghai"))

    planned = scheduler.planned_catch_up(now, ["cn"])
    assert [item["label"] for item in planned] == ["0930", "1030", "1300"]

    scheduler._round_report_path("cn", "0930", now).parent.mkdir(parents=True, exist_ok=True)
    scheduler._round_report_path("cn", "0930", now).write_text("done", encoding="utf-8")
    planned = scheduler.planned_catch_up(now, ["cn"])
    assert [item["label"] for item in planned] == ["1030", "1300"]


def test_future_only_scheduler_applies_the_round_gate_without_adding_macro_or_catchup(monkeypatch, tmp_path):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime.now(timezone)
    intraday = (now + timedelta(hours=1)).strftime("%H:%M")
    closing = (now + timedelta(hours=2)).strftime("%H:%M")
    settings = {
        "timezone": str(timezone), "weekdays_only": False, "auto_rounds_enabled": True,
        "intraday_rounds": {"us": [intraday]}, "close_rounds": {"us": closing},
    }
    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK", tmp_path / "scheduler.lock")
    monkeypatch.setitem(scheduler.cfg.raw, "schedule", settings)
    monkeypatch.setitem(scheduler.cfg.raw, "markets", {"enable": ["us"]})
    monkeypatch.setitem(scheduler.cfg.raw, "autonomous", {"enabled": True, "operation_mode": "automatic"})

    background = scheduler.start(catch_up=False, include_macro=False)
    try:
        expected = {"us-" + intraday.replace(":", ""), "us-close", "settings-refresh"}
        assert {job.id for job in background.get_jobs()} == expected
        assert background.get_job("us-close").next_run_time > now

        refresh = background.get_job("settings-refresh").func
        settings["auto_rounds_enabled"] = False
        refresh()
        assert [job.id for job in background.get_jobs()] == ["settings-refresh"]
        settings["auto_rounds_enabled"] = True
        refresh()
        assert {job.id for job in background.get_jobs()} == expected
    finally:
        background.shutdown()


def test_decision_report_covers_candidates_holdings_and_fills():
    content = scheduler._decision_section({
        "screening": {"selected_symbols": ["NVDA", "MSFT"]},
        "account_before": {"holdings": [{"code": "AAPL"}]},
        "chair": {"decisions": [
            {"symbol": "NVDA", "action": "BUY", "confidence": 0.8, "reason": "trend"},
            {"symbol": "MSFT", "action": "HOLD", "confidence": 0.6, "reason": "wait"},
            {"symbol": "AAPL", "action": "SELL", "confidence": 0.9, "reason": "risk"},
        ]},
        "execution": {"fills": [{"code": "NVDA", "action": "BUY", "shares": 2, "price": 100}]},
    })
    assert "NVDA" in content and "买入/加仓" in content
    assert "MSFT" in content and "观望/继续持有" in content
    assert "AAPL" in content and "卖出/减仓" in content
    assert "已成交" in content


def test_decision_report_never_turns_missing_decision_into_hold():
    content = scheduler._decision_section({
        "screening": {"selected_symbols": ["NVDA"]},
        "chair": {"decisions": []},
        "execution": {"fills": []},
    })
    assert "未形成决策" in content
    assert "观望/继续持有" not in content


def test_manual_mode_skips_scheduled_investment_jobs(monkeypatch):
    monkeypatch.setitem(scheduler.cfg.raw.setdefault("autonomous", {}), "operation_mode", "manual")
    monkeypatch.setattr(scheduler, "_run_intraday_job", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run")))
    scheduler._build_intraday_job("us", "21:35", "2135")()


def test_run_investment_cycle_uses_unique_complete_round_label(monkeypatch):
    captured = {}
    monkeypatch.setattr(scheduler, "_now", lambda value=None: datetime(2026, 8, 12, 22, 1, 2, tzinfo=ZoneInfo("Asia/Shanghai")))
    monkeypatch.setattr(scheduler, "_run_intraday_job", lambda market, time_str, label, **kwargs: captured.update({"market": market, "label": label}) or {"status": "generated"})
    assert scheduler.run_investment_cycle("us", label="chat")["status"] == "generated"
    assert captured == {"market": "us", "label": "chat-220102"}


def _fake_cycle_result() -> dict:
    return {
        "status": "generated",
        "report_text": "本轮摘要",
        "screening": {"selected_symbols": ["NVDA", "MSFT"]},
        "account_before": {"holdings": [{"code": "AAPL"}]},
        "chair": {"decisions": [
            {"symbol": "NVDA", "action": "BUY", "confidence": 0.8, "reason": "trend"},
            {"symbol": "MSFT", "action": "HOLD", "confidence": 0.6, "reason": "wait"},
            {"symbol": "AAPL", "action": "SELL", "confidence": 0.9, "reason": "risk"},
        ]},
        "execution": {"fills": [{"code": "NVDA", "action": "BUY", "shares": 2, "price": 100}]},
    }


@pytest.fixture(autouse=True)
def _clear_cycle_runner():
    yield
    scheduler.set_cycle_runner(None)


def test_complete_round_orchestrates_cycle_report_and_notification(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "_latest_macro_excerpt", lambda: "macro")
    monkeypatch.setattr(scheduler, "_account_context", lambda market: {"account": {}, "holding_snapshots": []})
    monkeypatch.setattr(scheduler, "_deliver_completed_report", lambda *args, **kwargs: {"status": "delivered"})
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.evaluate_pending",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.reflect_cycle",
        lambda *args, **kwargs: {"status": "recorded"},
    )
    calls = []
    scheduler.set_cycle_runner(lambda market, cycle_type, context: calls.append((market, cycle_type, context)) or _fake_cycle_result())
    current = datetime(2026, 8, 12, 22, 1, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = scheduler._run_intraday_job("us", "22:01", "button-220100", now=current, scheduled_at=current)
    content = Path(result["report"]).read_text(encoding="utf-8")

    assert result["status"] == "generated"
    assert result["notification"]["status"] == "delivered"
    assert "模式：手动整轮" in content
    assert "本轮摘要" in content
    assert "NVDA" in content and "买入/加仓" in content
    assert "MSFT" in content and "观望/继续持有" in content
    assert "AAPL" in content and "卖出/减仓" in content
    assert "已成交" in content
    assert len(calls) == 1
    assert calls[0][0] == "us" and calls[0][1] == "intraday"
    assert calls[0][2]["label"] == "button-220100"
    assert calls[0][2]["macro_excerpt"] == "macro"


def test_cycle_without_runner_writes_skipped_report(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "_account_context", lambda market: {"account": {}, "holding_snapshots": []})
    monkeypatch.setattr(scheduler, "_deliver_completed_report", lambda *args, **kwargs: {"status": "delivered"})
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.evaluate_pending",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.reflect_cycle",
        lambda *args, **kwargs: {"status": "recorded"},
    )
    current = datetime(2026, 8, 12, 22, 1, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = scheduler._run_intraday_job("us", "22:01", "2135", now=current, scheduled_at=current)
    content = Path(result["report"]).read_text(encoding="utf-8")

    assert result["status"] == "generated"
    assert result["autonomous"]["status"] == "skipped"
    assert "cycle_runner_unavailable" in content


def test_us_evening_misfire_keeps_original_schedule_date(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "_account_context", lambda market: {"account": {}, "holding_snapshots": []})
    monkeypatch.setattr(scheduler, "_latest_macro_excerpt", lambda: "")
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.evaluate_pending",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "engine.investment.reflection.InvestmentReflectionService.reflect_cycle",
        lambda *args, **kwargs: {"status": "recorded"},
    )
    scheduler.set_cycle_runner(lambda market, cycle_type, context: {"status": "no_trade", "execution": {"fills": []}})
    actual = datetime(2026, 8, 11, 1, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    scheduled = scheduler._scheduled_reference(actual, "21:35")
    assert scheduled == datetime(2026, 8, 10, 21, 35, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = scheduler._run_intraday_job("us", "21:35", "2135", now=actual, scheduled_at=scheduled)
    assert result["status"] == "generated"
    assert (tmp_path / "20260810-us-2135.md").exists()
    assert not (tmp_path / "20260811-us-2135.md").exists()


def test_report_claim_prevents_duplicate_job_execution(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REPORT_DIR", tmp_path)
    now = datetime(2026, 8, 11, 10, 31, tzinfo=ZoneInfo("Asia/Shanghai"))
    report = scheduler._round_report_path("cn", "1030", now)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.with_suffix(report.suffix + ".lock").write_text("busy", encoding="utf-8")
    scheduler.set_cycle_runner(lambda market, cycle_type, context: (_ for _ in ()).throw(AssertionError("must not run")))

    result = scheduler._run_intraday_job("cn", "10:30", "1030", now=now, scheduled_at=now.replace(minute=30))
    assert result["status"] == "in_progress"


def test_scheduler_process_lease_blocks_duplicate_instances(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK", tmp_path / "scheduler.lock")
    first = scheduler.start(catch_up=False)
    try:
        with pytest.raises(RuntimeError, match="调度器已经在运行"):
            scheduler.start(catch_up=False)
    finally:
        first.shutdown(wait=False)
    second = scheduler.start(catch_up=False)
    second.shutdown(wait=False)


def test_scheduler_lease_converts_windows_share_violation_to_running_error(monkeypatch, tmp_path):
    lease = scheduler.ProcessLease(tmp_path / "scheduler.lock")

    def denied(*args, **kwargs):
        raise PermissionError("Windows sharing violation")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(RuntimeError, match="调度器已经在运行"):
        lease.acquire()


def test_scheduler_registers_macro_job(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK", tmp_path / "scheduler.lock")
    monkeypatch.setattr(scheduler, "run_catch_up", lambda: [])
    instance = scheduler.start(catch_up=False)
    try:
        job_ids = {job.id for job in instance.get_jobs()}
        assert "macro-daily" in job_ids
        assert "cn-0930" in job_ids
    finally:
        instance.shutdown(wait=False)
