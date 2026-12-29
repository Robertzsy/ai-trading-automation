"""Offline guards for the US shadow pipeline. All prices and votes here are fixtures."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import pytest
import sqlite3
from zoneinfo import ZoneInfo


from engine import analysis_runs, analysis_rounds, validation
from engine.analysis_reports import ballot_section
from engine.localization import language_scope
from engine.research_evaluation import paired_books, outcome_summary, weekly_snapshot
from engine.screening.comparison import new_plan, advance, compare_watches, comparison
from engine.trading.protection import protection_gap

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize("language", ["zh", "en"])
def test_strategy_report_separates_scores_intents_and_program_decision(language):
    card = dict(scores=dict(growth=8, earnings_quality=6, valuation=None, trend=7, volume_price=4, events=None),
                coverage=4, overall_score=6.25, stance="bullish", sentiment=0)
    intents = dict(trader="probe", draft="normal", risk="wait", final="reserve")
    row = dict(symbol="ABC", action="WATCH", target_weight=0,
               buy_consensus=dict(scorecard=card, intents=intents, blockers=["contraindication"]))
    with language_scope(language):
        report = "\n".join(ballot_section({"decisions": [row]}))
    assert "| ABC | 8 | 6 | — | 7 | 4 | — | 4/6 | 6.25 |" in report
    assert ("偏多 | 0 |" if language == "zh" else "bullish | 0 |") in report
    assert ("试探 / 正常买入 / 等待 / 交由量化" if language == "zh" else "probe / normal / wait / reserve") in report
    assert "| WATCH | — |" in report


def test_report_uses_computed_stop_scenario_only_at_matching_weight():
    scenario = dict(quote=63.76, stop=60.65, target=75, net_loss_pct=5.061109, net_gain_pct=17.392667,
                    weight=.01, net_account_loss_pct=.050611)
    row = dict(symbol="ABC", action="BUY", downside_stop=60.65, upside_target=75, target_weight=.01,
               buy_consensus={"votes": 4}, entry_review=dict(price=63.76, stop_scenario=scenario))

    def report():
        return "\n".join(ballot_section({"decisions": [row]}))

    assert "0.0506%" in report()
    row["target_weight"] = .005
    assert "0.0506%" not in report()
    row.update(action="WATCH", target_weight=0)
    assert "+17.39%" in report() and "0.0506%" not in report()
    row["entry_review"]["price"] = 64
    assert "+17.39%" not in report()


NOW = datetime(2026, 12, 28, 11, 0, tzinfo=NY)
START = datetime(2026, 12, 24, 11, 0, tzinfo=NY)
WATCH = dict(symbol="ABC", action="WATCH", watch_trigger=105, watch_expiry_days=1,
             max_buy_price=100, downside_stop=91, upside_target=121, watch_direction="above",
             entry_review=dict(price=99, time=START.isoformat()))


def quote(price, at=NOW):
    return dict(price=price,time=at.isoformat())


def plan(**patch):
    return new_plan(dict(WATCH, **patch), "slot", START.isoformat())


def test_holiday_queue_cannot_authorize_execution_or_revive_expired_plan():
    first = advance(plan(), quote(109), NOW)
    assert first["state"] == "queued" and first["remaining"] == 0 and first["over_ceiling"]
    assert advance(first, quote(109), NOW) == first
    later = NOW + timedelta(minutes=5)
    assert advance(first, quote(98,later),later)["crossed_at"] == NOW.isoformat()
    assert advance(first, quote(98,later),NOW+timedelta(days=1))["state"] == "expired"
    assert advance(plan(), quote(122), NOW)["state"] == "invalidated"
    assert advance(plan(), quote(88), NOW)["state"] == "invalidated"
    assert advance(plan(), quote(110,START), NOW)["state"] == "watching"
    assert advance(plan(watch_direction="below",watch_trigger=95),quote(94),NOW)["state"] == "queued"
    assert plan(watch_direction=None)["state"] == "unspecified"
    assert plan(watch_expiry_days=None)["state"] == "unspecified"
    assert plan(watch_expiry_days=-1)["state"] == "unspecified"


def test_long_plan_survives_rotation_week_and_does_not_replace_operating_picks(monkeypatch):
    monkeypatch.setenv("ATA_WATCH_COMPARISON","1")
    monkeypatch.setenv("ATA_RANK_COMPARISON","1")
    run = dict(cycle_id="old",market="us",scheduled_slot=True,status="completed",symbols=["ABC"],
               completed_at=(START-timedelta(days=10)).isoformat(),decisions=[dict(WATCH,watch_expiry_days=20)])
    snapshots = {"ABC":{"realtime":quote(108)}}
    scored = [dict(symbol=s, quality_score=score, price=108) for s,score in
              (("AAA",85),("BBB",80),("CCC",79),("DDD",76),("ABC",70),("LOW",54))]
    audit = dict(candidates=deepcopy(scored),research_symbols=["AAA","BBB","CCC","DDD"])
    original = deepcopy(audit)
    comparison(audit,scored,{},snapshots,[run],{},[],NOW,"neutral")
    assert audit["research_symbols"] == original["research_symbols"] and audit["candidates"] == original["candidates"]
    assert audit["watch_comparison"]["ABC"]["disposition"] == "capacity_or_rank"
    assert audit["rank_comparison"]["selected"][0] == "ABC"
    assert "LOW" not in audit["rank_comparison"]["selected"]
    history = {"ABC":dict(today=2,cycle="old",price=92,watch={},action="WATCH",reason="old")}
    comparison(audit,scored,{},snapshots,[run],history,[],NOW,"neutral")
    assert "ABC" not in audit["rank_comparison"]["selected"]
    run2 = dict(run,cycle_id="new",completed_at=(NOW-timedelta(minutes=20)).isoformat(),
                decisions=[dict(symbol="ABC",action="HOLD")])
    assert compare_watches([run2,run],snapshots,[],[],NOW) == {}


def test_isolated_run_cannot_become_an_approvable_order(tmp_path,monkeypatch):
    monkeypatch.setattr(analysis_runs, "runtime_dir", lambda:tmp_path)
    monkeypatch.setenv("ATA_RESEARCH_STUDY","roles-v2")
    request = dict(cycle_id="isolated", market="us",label="role-study",symbols=["ABC"],submit=False)
    run = analysis_runs.start_or_resume(request)
    assert run["research_study"] == "roles-v2" and run["research_policy"]["limits"]
    monkeypatch.delenv("ATA_RESEARCH_STUDY")
    assert analysis_runs.start_or_resume(request)["research_study"] == "roles-v2"
    row = dict(symbol="ABC",action="WATCH",confidence=.7,target_weight=0,
               buy_consensus=dict(blockers=["pending_condition"],votes=2))
    saved = analysis_runs.update(dict(cycle_id="isolated",stage="final_decision",event="execution_ready",
                                      decisions=[row],result={"decisions":[row]}))
    assert saved["status"] == "completed" and "decision_fingerprint" not in saved
    assert saved["execution"] == dict(status="study_only", fills=[])
    assert "2/4" in "\n".join(ballot_section(saved))
    with pytest.raises(ValueError):
        analysis_runs.start_or_resume(dict(request,cycle_id="disabled"))
    assert "research_study" not in analysis_runs.start_or_resume(dict(request,cycle_id="normal",label="new"))
    monkeypatch.setenv("ATA_RESEARCH_STUDY","roles-v2")
    assert "research_study" not in analysis_runs.start_or_resume(dict(request,cycle_id="scheduled",label="0130"),scheduled_slot=True)


def test_protection_stale_or_partial_is_not_success(tmp_path):
    path=tmp_path/"guard.json"
    assert protection_gap("us", NOW, path)
    assert not protection_gap("us", NOW.replace(hour=9,minute=35),path)
    for age,status,stale in [(599,"checked",False),(601,"empty",True),(21,"partial",True),(12,"error",True)]:
        path.write_text(json.dumps(dict(market="us",status=status,checked_at=(NOW-timedelta(seconds=age)).isoformat())))
        assert protection_gap("us",NOW,path) is stale


def test_recovery_requires_owner_release_and_does_not_replay(monkeypatch,tmp_path):
    from engine.portfolio import account
    from engine.runtime_lock import AtomicClaim
    from engine.trading import decision_execution
    monkeypatch.setattr(analysis_runs,"runtime_dir",lambda:tmp_path)
    monkeypatch.setattr(analysis_rounds,"_lease_path",lambda k:tmp_path/(k+".lock"))
    monkeypatch.setattr(analysis_runs,"stale_after",lambda row,seconds:row["status"]=="running")
    monkeypatch.setattr(account,"load",lambda:{"execution_receipts":{"slot":{"fills":[]}}})
    monkeypatch.setattr(decision_execution,"IDEMPOTENCY_DIR",tmp_path)
    analysis_runs.start_or_resume(dict(cycle_id="slot",market="us",symbols=["ABC"]),scheduled_slot=True)
    claim = AtomicClaim(analysis_rounds._lease_path("slot"),check_owner=True)
    assert claim.acquire()
    analysis_rounds.recover_on_startup(scheduled_only=True)
    assert analysis_runs.get("slot")["status"] == "running"
    claim.release()
    analysis_rounds.recover_on_startup(scheduled_only=True)
    result = analysis_runs.get("slot")
    assert result["status"] == "failed" and "回执" in result["error"]
    analysis_rounds.recover_on_startup(scheduled_only=True)
    assert analysis_runs.get("slot") == result


def frame(key, offset, price, votes, weight=.01):
    when=NOW+timedelta(minutes=offset)
    return dict(id=key,time=when,prices={"ABC":price},times={"ABC":when.isoformat()},
                market={"trading":{"lot_size":1,"commission_rate":.001}},auto={},trading={},
                decisions=[dict(symbol="ABC",action="BUY",confidence=.9,target_weight=weight,
                                downside_stop=90,max_buy_price=100,upside_target=118,
                                buy_consensus={"votes":votes})] if votes else [])


def test_two_budgets_use_deltas_and_keep_costs_and_gaps_separate():
    ticks=[frame("one",0,99,3),frame("two",10,98,3),frame("three",20,99,4,.04),frame("mark",30,105,0)]
    blocked=paired_books(ticks,cash=100000)["books"]["three_or_four"]
    assert len(blocked["tradeHistory"])==1
    ticks[2]["decisions"][0]["probe_research"] = dict(source="one",new_evidence=["event2"],coverage=4)
    snapshot=deepcopy(ticks)
    result=paired_books(ticks+[ticks[-1]],cash=100000,slippage_bps=5)
    assert result["comparable"] and ticks==snapshot
    a,b=result["books"].values()
    assert [t["shares"] for t in a["tradeHistory"]] == [40]
    assert [t["shares"] for t in b["tradeHistory"]] == [10,30]
    assert a["fees"]>0 and b["fees"]>0 and len(b["marks"])==4
    assert b["holdings"][0] is not a["holdings"][0]
    ticks[-1]["prices"]={}
    missing=paired_books(ticks,cash=100000)
    assert not missing["comparable"] and missing["equity_difference"] is None
    assert paired_books([frame("cap",0,100,4)],cash=100000,slippage_bps=10)["books"]["four_only"]["holdings"]==[]


def test_direction_outcomes_deduplicate_first_per_new_york_day():
    db=sqlite3.connect(":memory:")
    db.executescript(validation.SCHEMA)
    for key,action in [("first","WATCH"),("later","BUY")]:
        validation._insert(db,"research",key,"us","ABC",action,
                           (NOW+timedelta(minutes=int(key=="later"))).isoformat(),{})
    db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               ("research:first:us:ABC",20,"a","b","observed",.08,.03,.05,None,"quote","SPY","t"))
    result=outcome_summary(db,NOW.date(),NOW.date()+timedelta(days=1))
    assert len(result["groups"])==3
    assert all(r["group"]=="WATCH" and r["records"]==1 for r in result["groups"])
    assert result["examples_20d"]["missed"][0]["symbol"]=="ABC"
    db.close()


def test_weekly_report_splits_frozen_buy_vote_and_operating_fill(tmp_path):
    key = "20261228T2330-us-2330"
    tick = frame(key, 0, 99, 3)
    completed = (NOW-timedelta(seconds=2)).isoformat()
    run = dict(market="us", scheduled_slot=True, cycle_id=key, started_at=completed, status="completed",
               symbols=["ABC"], decisions=tick["decisions"], decision_fingerprint="fixture",
               checkpoints={"final_decision":dict(completed_at=completed,result={"decisions":tick["decisions"]})})
    audit = dict(market="us", idempotency_key=key, decision_fingerprint="fixture", generated_at=NOW.isoformat(),
                 prices=tick["prices"], quote_times=tick["times"],
                 comparison=dict(auto={},trading={},market=tick["market"],blocked=[]))
    paths = [tmp_path/"analysis_runs"/(key+".json"), tmp_path/"trading/audit/20261228-110000-us-2330.json"]
    for path,record in zip(paths,(run,audit)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
    db=sqlite3.connect(":memory:")
    db.executescript(validation.SCHEMA)
    week=weekly_snapshot(db,tmp_path,NOW)
    assert week["counts"]["research_buy"] == 1 and week["counts"]["executed_buy"] == 0
    assert week["comparison"]["comparable"] and week["comparison"]["equity_difference"] < 0
    audit["quote_times"]["ABC"]=(NOW-timedelta(seconds=10)).isoformat()
    paths[1].write_text(json.dumps(audit))
    week=weekly_snapshot(db,tmp_path,NOW)
    assert week["comparison"]["equity_difference"] is None and week["unusable_quotes"]
    db.close()


def test_probe_slot_only_with_fill_and_new_company_event():
    from engine.screening.comparison import probe_research
    run=dict(market="us",scheduled_slot=True,status="completed",cycle_id="prior",
             decisions=frame("one",0,90,3)["decisions"],execution={"fills":[]})
    candidates=[dict(symbol="ABC",daily_events=[dict(event_id="new",association="company")])]
    assert not probe_research(["ABC"],[run],candidates)
    run["execution"]["fills"]=[dict(code="ABC",action="BUY")]
    assert probe_research(["ABC"],[run],candidates)["ABC"]["requires_votes"]==4
    run["checkpoints"]={"screening":{"result":{"candidates":candidates}}}
    assert not probe_research(["ABC"],[run],candidates)
