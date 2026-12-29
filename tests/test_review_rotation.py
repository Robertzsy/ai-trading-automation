from datetime import datetime
from zoneinfo import ZoneInfo

from engine import analysis_runs
from engine.screening.daily_signals import rank_and_select
from engine.screening.rotation import holding_reviews, review_history


NOW = datetime(2026, 12, 15, 1, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


def run(when="2026-12-14T15:40:00+00:00", **kwargs):
    return dict({
        "status": "completed", "market": "us", "scheduled_slot": True, "completed_at": when,
        "cycle_id": when, "symbols": ["X"],
        "checkpoints": {
            "screening": {"result": {"candidates": [{"symbol": "X", "price": 101}]}},
            "final_decision": {"result": {"decisions": [
                {"symbol": "X", "action": "WATCH", "watch_trigger": 100, "watch_expiry_days": 2,
                 "upside_target": 115, "downside_stop": 95},
            ]}},
        },
    }, **kwargs)


def select(history, price, *, quality=70, held=()):
    ranked = [dict(symbol="X", quality_score=quality, price=price),
              dict(symbol="Y", quality_score=68, price=52)]
    return rank_and_select(ranked, {}, "us", limit=1, minimum_score=55,
                           history=history, held=held)


def test_same_exchange_day_rotation_uses_only_completed_slots():
    history = review_history([run(), run(status="running"), run(status="failed"),
                              run(scheduled_slot=False), run(market="hk"),
                              run("2026-12-14T18:00:00+00:00")], "us", NOW)
    assert history["X"]["today"] == 1
    candidates, picks = select(history, 101)
    assert picks[0]["symbol"] == "Y"
    assert next(x for x in candidates if x["symbol"] == "X")["excluded_reason"] == "same_session_repeat"
    assert select(history, 100, quality=55)[1][0]["recheck_reason"] == "watch_crossed"
    assert select(history, 100, quality=54)[1][0]["symbol"] == "Y"
    assert select(history, 100, held=["X"])[1][0]["symbol"] == "Y"
    assert select(history, 105)[1][0]["recheck_reason"] == "price_move"
    assert select(history, 101, held=["Y"])[1] == []
    twice = review_history([run(), run("2026-12-14T16:30:00+00:00")], "us", NOW)
    assert select(twice, 100)[1][0]["symbol"] == "Y"


def test_prior_session_and_expiry_are_not_permanent_exclusions():
    history = review_history([run("2026-12-11T19:00:00+00:00")], "us", NOW)
    assert history["X"]["watch"] == {} and history["X"]["today"] == 0
    assert select(history, 100, quality=69)[1][0]["symbol"] == "Y"
    assert select(history, 100, quality=80)[1][0]["symbol"] == "X"
    assert select(history, 100, quality=55, held=["Y"])[1][0]["research_score"] == 55


def test_holdings_use_only_actual_fresh_quotes():
    data = holding_reviews(["X", "Y", "Z"], {
        "X": {"realtime": {"price": 123, "time": "2026-12-14 12:29:00"}},
        "Y": {"realtime": {"price": 123, "time": "2026-12-14 12:05:00"}},
    }, {}, "us", NOW)
    assert [v["fresh"] for v in data.values()] == [True, False, False]


def test_research_intent_survives_receipt_and_double_start(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis_runs, "runtime_dir", lambda: tmp_path)
    params = dict(cycle_id="test-rotation", market="us", symbols=[])
    analysis_runs.start_or_resume(params, scheduled_slot=True)
    state = analysis_runs.start_or_resume(dict(params, symbols=["X"], holding_symbols=["MOD"], expected_agents=14))
    assert state["holding_symbols"] == ["MOD"] and state["symbols"] == ["X"]
    decisions = [{"symbol": "X", "action": "WATCH", "watch_trigger": 100}]
    analysis_runs.update(dict(cycle_id="test-rotation", event="execution_ready",
                              stage="final_decision", decisions=decisions))
    saved = analysis_runs.finish(dict(cycle_id="test-rotation", decisions=[{"symbol": "X", "action": "HOLD"}]))
    assert saved["decisions"] == decisions
