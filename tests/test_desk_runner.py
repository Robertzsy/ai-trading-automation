"""Scheduler runner for the desk: folds a finished cycle into the scheduler result shape."""
from __future__ import annotations

import pytest

from engine.desk.runner import create_runner


class StubDesk:
    def __init__(self):
        self.started = None

    def start_cycle(self, **kwargs):
        self.started = kwargs
        return {"cycle_id": "cyc-20261128-hk-1", "status": "running"}

    def status(self, cycle_id):
        return {"cycle": {"status": "completed"}, "usage": {"cache_hit_pct": 88.0}}

    def artifacts(self, cycle_id):
        return [{"name": "final_decision", "artifact": {
            "summary": "结论：建仓 8%",
            "decisions": [{"symbol": "00700", "action": "BUY", "target_weight": 0.08}],
        }}]


def test_runner_folds_completed_cycle(monkeypatch):
    monkeypatch.setenv("DESK_CYCLE_TIMEOUT", "5")
    desk = StubDesk()
    runner = create_runner(desk)
    result = runner("hk", "intraday", {"symbols": ["00700"], "label": "auto"})
    assert result["status"] == "generated"
    assert result["decisions"][0]["symbol"] == "00700"
    assert result["desk_cycle_id"] == "cyc-20261128-hk-1"
    assert "desk_cache=88.0%" in result["warnings"]
    assert desk.started["market"] == "hk"
    assert desk.started["symbols"] == ["00700"]


class FailedDesk(StubDesk):
    def status(self, cycle_id):
        return {"cycle": {"status": "escalated"}, "usage": {"cache_hit_pct": None},
                "escalation": {"reason": "gate blocked"}}

    def artifacts(self, cycle_id):
        return []


def test_runner_reports_escalation(monkeypatch):
    monkeypatch.setenv("DESK_CYCLE_TIMEOUT", "5")
    result = create_runner(FailedDesk())("hk", "intraday", {"symbols": ["00700"]})
    assert result["status"] == "error"
    assert "gate blocked" in result["error"]


def test_runner_skips_without_symbols(monkeypatch):
    monkeypatch.setattr("engine.desk.runner._symbols", lambda market: [])
    result = create_runner(StubDesk())("hk", "intraday", {})
    assert result["status"] == "skipped"
    assert result["reason"] == "desk_no_symbols"
