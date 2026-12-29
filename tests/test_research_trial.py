import json
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from engine import analysis_runs, analysis_rounds, dsh_bridge, paths, scheduler, scheduled_retry, validation
from engine import research_trial as trial, research_paths as traces, research_comparison as comparison
from engine.screening.rotation import review_history

NY = ZoneInfo("America/New_York")
BJT = ZoneInfo("Asia/Shanghai")
CLOSE = datetime(2026,12,22,5,10,tzinfo=BJT)
META = dict(enabled=True,first_monday="2026-12-21",weeks=8,baseline_tokens_per_symbol=100,paths=True)
PLAN = dict(symbol="ABC",watch_trigger=97,watch_direction="below",watch_expiry_days=2,origin=100,
            max_buy_price=101,downside_stop=90,upside_target=122,action="WATCH",entry_review={"price":100})


@pytest.fixture
def setup(tmp_path,monkeypatch):
    (tmp_path/"validation").mkdir(exist_ok=True)
    (tmp_path/"validation"/"close-trial.json").write_text(json.dumps(META),encoding="utf-8")
    for module in (paths,analysis_runs,analysis_rounds,trial,traces):
        monkeypatch.setattr(module,"runtime_dir",lambda:tmp_path, raising=False)
    monkeypatch.setattr(scheduled_retry,"_has_submission",lambda key:False)
    monkeypatch.setitem(scheduler.cfg.raw,"autonomous",{"auto_execute":True,"enabled":True})
    monkeypatch.setitem(scheduler.cfg.raw,"trading",{"mode":"paper"})
    monkeypatch.setattr(analysis_runs,"_now",lambda:CLOSE.isoformat())
    return tmp_path


def context(at=CLOSE):
    return dict(scheduled_at=at, now=at+timedelta(seconds=2), label="close", output_language="zh")


def test_calendar_control_and_no_replacement_outside_window(setup):
    select = lambda c:trial.assign("us","close",c,"paper")
    assert select(context())["arm"]=="roles-v2"
    assert select(context(CLOSE+timedelta(days=1)))["arm"]==trial.CONTROL
    assert select(context(CLOSE+timedelta(days=7)))["arm"]==trial.CONTROL
    assert select(context(CLOSE+timedelta(days=3,hours=-3)))["arm"]==trial.CONTROL
    for d in (-7,4,5,56):
        assert select(context(CLOSE+timedelta(days=d))) is None
    assert select(context(CLOSE-timedelta(hours=1))) is None
    assert not select(dict(context(),catch_up=True))
    assert not select(dict(context(),trigger="manual"))
    for args in [("us","intraday","paper"),("hk","close","paper"),("us","close","live")]:
        assert not trial.assign(*args[:2],context(),args[2])
    assert not trial.guard([],trial.settings(setup))
    (setup/"validation"/"close-trial.json").unlink()
    assert not select(context())


def test_spend_guard_does_not_resume_or_count_retries_as_new_days(setup):
    spec = trial.settings(setup)
    rows=[dict(status="completed",unit=111,symbols=4,incident=False,day=str(i)) for i in range(3)]
    assert trial.guard(rows,spec)=="three_expensive_close_days"
    assert not trial.guard(rows[:2],spec)
    assert trial.guard(rows+rows,spec)=="isolation_or_duplicate"
    assert trial.guard([dict(r,unit=None) for r in rows],spec)=="consecutive_failures_or_unknown_cost"
    assert trial.guard(rows+[dict(rows[-1],day="5",unit=20)],spec)=="three_expensive_close_days"


@pytest.mark.parametrize("offset,arm",[(0,trial.TREATMENT),(1,trial.CONTROL)])
def test_scheduled_retry_freezes_arm_and_cannot_submit(setup,monkeypatch,offset,arm):
    ctx=context(CLOSE+timedelta(days=offset))
    key=dsh_bridge._cycle_id("us",ctx)
    calls=[]
    monkeypatch.setattr(scheduled_retry,"_retry_budget",lambda *a:120)
    monkeypatch.setattr(scheduled_retry.time,"sleep",lambda seconds:None)
    def runner(market,kind,info):
        saved=analysis_runs.get(key)
        assert info["close_trial"]["arm"]==saved["research_study"]==arm
        assert trial.protocol(saved) == ("plans-v3-examples" if arm == trial.TREATMENT else trial.CONTROL)
        assert not saved["submit"]
        assert "submit=false" in dsh_bridge._round_task(market,kind,info)
        calls.append(key)
        if len(calls)==1:
            analysis_runs.finish(dict(cycle_id=key,error="timeout"),failed=True)
            return dict(status="error")
        assert info["retry_submit"] is False
        analysis_runs.start_or_resume(dict(cycle_id=key,market="us",symbols=["ABC"],submit=True))
        analysis_runs.update(dict(cycle_id=key,stage="final_decision",event="execution_ready",
                                  decisions=[PLAN],result={"decisions":[PLAN]}))
        return dict(status="generated")
    out=scheduled_retry.run_slot("us","close",ctx,runner)
    assert len(calls)==2 and out["automatic_retry"] and out["research_study"]==arm
    saved=analysis_runs.get(key)
    assert saved["status"]=="completed" and "decision_fingerprint" not in saved
    assert saved["execution"]["status"]=="study_only" and not saved["submit"]
    assert not review_history([saved],"us",CLOSE)
    assert (setup/"validation"/"watch-plans"/(key+".json")).is_file()
    assert scheduled_retry.run_slot("us","close",ctx,runner)["status"]=="skipped"
    body=scheduler._build_report_content(dict(out,output_language="zh"),"close")
    assert arm in body and "仅记录" in body


def test_manual_request_cannot_claim_trial(setup):
    request=dict(cycle_id="forged",market="us",label="close",close_trial={"arm":trial.TREATMENT},submit=True)
    assert not analysis_runs.start_or_resume(request).get("research_study")
    with pytest.raises(ValueError):
        analysis_runs.start_or_resume(dict(request,cycle_id="invalid"),close_trial=request["close_trial"],scheduled_slot=True)


def test_price_paths_common_exit_fees_gaps_threshold_and_prerequisite():
    ready=CLOSE.astimezone(NY)
    days=traces._days(ready.date(),5)
    assert date(2026,12,25) not in days
    quotes=[]
    for d in days:
        start=traces._stamp(d,"09:30")
        while start<traces._close(d):
            quotes.append((start,100))
            start+=timedelta(minutes=5)
    quotes[1]=(quotes[1][0],96)
    quotes[-1]=(quotes[-1][0],110)
    def calc(p=PLAN,q=quotes,now=traces._close(days[-1])):
        return traces.evaluate(p,ready,days,q,now,dict(commission_rate=.001,slippage=.001))
    result=calc()
    assert result["crossed"] and result["waited"]>result["immediate"]>0
    assert result["immediate"]<.1
    assert calc(q=quotes[3:])["status"]=="missing_quotes"
    assert calc(now=ready)["status"]=="pending"
    assert calc(dict(PLAN,watch_direction=None))["status"]=="unspecified"
    assert calc(dict(PLAN,watch_trigger=94))["waited"]==0
    assert calc(dict(PLAN,prerequisite="volume"))["outcome"]=="requires_confirmation"
    assert calc(dict(PLAN,max_buy_price=96))["outcome"]=="outside_limits"
    assert calc(dict(PLAN,downside_stop=96))["outcome"]=="invalidated"


def test_study_outcomes_separate_from_paper_and_no_survivor_bias(setup):
    key="20261222T0510-us-close"
    info=trial.assign("us","close",context(),"paper")
    analysis_runs.start_or_resume(dict(cycle_id=key,label="close",market="us",symbols=["ABC"]),scheduled_slot=True,close_trial=info)
    analysis_runs.update(dict(cycle_id=key,stage="final_decision",event="execution_ready",decisions=[PLAN],result={"decisions":[PLAN]}))
    db=sqlite3.connect(":memory:")
    db.executescript(validation.SCHEMA)
    validation._ingest(db,setup)
    validation._ingest(db,setup)
    assert db.execute("select stage from observations").fetchall()==[("close_study",)]
    now=CLOSE+timedelta(days=32)
    for s,chosen,trial_pick in (("ABC",True,False),("XYZ",False,True),("DEF",False,False)):
        validation._insert(db,"screening","event","us",s,"selected" if chosen else "not_selected",
                           CLOSE.isoformat(),dict(study_selected=trial_pick,industry="x",research_score=65,factor_score=60),scored=True)
    for row in list(db.execute("select id,symbol from observations")):
        db.execute("insert into outcomes values (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (row[0],20,"d","d","observed",.03,.01,.02 if row[1]=="ABC" else .04,None,"x","x",now.isoformat()))
    report=comparison.compare(db,setup,now)
    assert report["arms"][trial.TREATMENT]["horizons"]["20"]["observed"]==1
    assert report["protocols"]["plans-v3-examples"]["horizons"]["20"]["observed"] == 1
    assert report["arms"][trial.CONTROL]["assigned"]==0 and not report["enough_for_first_review"]
    assert report["ranking"]["20"]["opportunity-v1"]["minus_v4"]==pytest.approx(.02)
    assert report["ranking"]["5"]["opportunity-v1"]["matched_rounds"]==0
    assert report["ranking"]["20"]["qualified_rest"]["n"]==1


@pytest.mark.parametrize("offset,version", [(8, "plans-v3-plain"), (10, "plans-v3-examples")])
def test_alternating_study_slots_never_change_legacy_checkpoints(setup, offset, version):
    at = CLOSE + timedelta(days=offset)
    meta = trial.assign("us", "close", context(at), "paper")
    key = dsh_bridge._cycle_id("us", context(at))
    saved = analysis_runs.start_or_resume(dict(cycle_id=key, market="us", label="close", symbols=["ABC"]),
                                          scheduled_slot=True, close_trial=meta)
    assert trial.protocol(saved) == version
    assert not saved["submit"]
    assert trial.protocol(dict(research_study="roles-v2", research_policy={})) == "roles-v2"


@pytest.mark.parametrize("trigger", [110, 111])
def test_research_alert_survives_an_old_target_even_on_different_ticks(trigger):
    from engine.screening.comparison import advance, new_plan
    cost = {"slippage": .001, "price_decimals": 2}
    ready = CLOSE.astimezone(NY)
    first = datetime(2026, 12, 22, 9, 31, tzinfo=NY)
    row = dict(PLAN, watch_direction="above", watch_trigger=trigger, upside_target=110, downside_stop=95)
    plan = new_plan(row, "fixture", ready.isoformat())
    ticks = [(first + timedelta(minutes=i), trigger if i else 110) for i in range(0, 390, 5)]
    for stamp, price in ticks[:2]:
        plan = advance(plan, dict(price=price, time=stamp.isoformat()), stamp)
    assert plan["state"] == "queued" and plan["needs_new_target"] and plan["original_plan_invalid"]
    outcome = traces.evaluate(row, ready, [first.date()], ticks, first.replace(hour=16), cost)
    assert outcome["outcome"] == "invalidated" and outcome["crossed"] and outcome["needs_new_target"]
    assert outcome["trigger_at"] == plan["crossed_at"] and not outcome["wait_in_range"]


def test_unselected_plan_is_a_separate_alert_not_an_extra_stock(setup):
    from engine.analysis_reports import _study_section
    from engine.trading.prices import paper_fill_price, buy_limit_rejection
    cost = {"slippage": .001, "price_decimals": 2}
    fill = paper_fill_price(100.95, "BUY", cost)
    assert fill == 101.05 and not buy_limit_rejection(101.09, fill)
    assert buy_limit_rejection(101.04, fill)
    card = dict(PLAN, plan_id="trend", net_reward_risk=.8, needs_new_plan=True, consensus={"votes": 0})
    row = dict(action="WATCH", symbol="ABC", entry_review={"price":100}, plan_reviews=[card])
    run = dict(market="us", scheduled_slot=True, status="completed", cycle_id="fixture", decisions=[row],
               completed_at=CLOSE.isoformat(), symbols=["ABC"], research_study=trial.TREATMENT,
               research_policy={"plan_version":"plans-v3"},
               checkpoints={"research_debate":{"result":[dict(symbol="ABC",plans=[card])]}})
    traces.archive(run, setup, cost)
    summary = traces.path_report(setup, trial.settings(setup), CLOSE)
    assert len(summary["rows"]) == 2 and all(x["status"] == "unspecified" for x in summary["rows"])
    assert len(summary["hypothesis_alerts"]) == 2
    assert all(x["status"] == "pending" and x["plan_id"] == "trend" for x in summary["hypothesis_alerts"])
    rendered = "\n".join(_study_section(run, False))
    assert "趋势反转" in rendered and "目标 122" in rendered and "0/4" in rendered and "到价复核 97" in rendered


def test_opportunity_protocol_is_explicit_non_submitting_and_pinned(setup, monkeypatch):
    monkeypatch.setenv("ATA_OPPORTUNITY_STUDY","1")
    meta = trial.assign("us", "close", context(), "paper")
    payload = dict(cycle_id="20261222T0510-us-close", market="us", label="close", symbols=["ABC"])
    saved = analysis_runs.start_or_resume(payload, scheduled_slot=True, close_trial=meta)
    assert trial.protocol(saved) == "opportunity-v4-r4-examples" and not saved["submit"]
    assert trial.protocol({"research_policy":{"plan_version":"opportunity-v4","plan_revision":2}}) == "opportunity-v4-r2-examples"
    assert trial.protocol({"research_policy":{"plan_version":"opportunity-v4"}}) == "opportunity-v4-examples"
    monkeypatch.delenv("ATA_OPPORTUNITY_STUDY")
    assert analysis_runs.start_or_resume(payload)["research_policy"] == saved["research_policy"]
    done = analysis_runs.update(dict(cycle_id=payload["cycle_id"],stage="final_decision",
        event="execution_ready",decisions=[dict(action="BUY",symbol="ABC",target_weight=.02)]))
    assert done["status"]=="completed" and "decision_fingerprint" not in done
    assert done["execution"]==dict(status="study_only",fills=[])


def _opportunity_archive(root, row, ready=CLOSE, cycle="v4-a"):
    run = dict(market="us", scheduled_slot=True, status="completed", completed_at=ready.isoformat(),
               decisions=[row], symbols=["ABC"], cycle_id=cycle, research_study="roles-v2",
               research_policy={"plan_version":"opportunity-v4"})
    traces.archive(run, root, {"slippage":.001,"price_decimals":2})


def _session_samples(root, values):
    start = datetime(2026,12,22,9,31,tzinfo=NY)
    folder=root/"validation"/"watch-quotes"
    folder.mkdir(exist_ok=True)
    with (folder/"20261222.jsonl").open("w", encoding="utf-8") as stream:
        for i in range(78):
            at=(start+timedelta(minutes=5*i)).isoformat()
            stream.write(json.dumps(dict(at=at,ticks={"ABC":[at,values[min(i,len(values)-1)]]}))+"\n")
    return start


def test_opportunity_reviews_first_observed_trigger_once_and_never_places_an_order(setup):
    _opportunity_archive(setup,dict(PLAN,prerequisite="stabilization",watch_trigger=104,
                                  watch_direction="above",needs_new_plan=True))
    start = _session_samples(setup,[100,105,102])
    assert traces.due_rechecks(setup,start)==[]
    [due]=traces.due_rechecks(setup,start+timedelta(minutes=6))
    assert due["symbol"]=="ABC" and due["needs_new_plan"] and due["price"]==105
    assert traces.due_rechecks(setup,start+timedelta(days=2))==[]
    _opportunity_archive(setup,dict(action="WATCH",symbol="ABC",entry_review={"price":102}),
                         start+timedelta(minutes=8),"v4-b")
    assert traces.due_rechecks(setup,start+timedelta(minutes=10))==[]


def test_opportunity_path_uses_only_observed_marks_and_separates_approval_from_price(setup):
    _opportunity_archive(setup,dict(PLAN,prerequisite="confirm",opportunity_score=72,
                                   buy_consensus=dict(votes=3,permission="pending")))
    start=_session_samples(setup,[100,96,89,125,108])
    assert traces.due_rechecks(setup,start+timedelta(minutes=12))==[]
    rows=traces.path_report(setup,trial.settings(setup),start.replace(hour=16))["rows"]
    assert [r["horizon"] for r in rows]==[1,5,10,20]
    first=rows[0]
    assert first["status"]=="observed" and first["immediate_path"]["first_hit"]=="stop"
    assert first["trigger_path"]["first_hit"]=="stop" and first["outcome"]=="requires_confirmation"
    assert first["trigger_mark"]>0 and first["waited"] is None
    assert first["price_only_delta"] == pytest.approx(first["trigger_mark"]-first["immediate"])
    assert all(r["status"]=="pending" for r in rows[1:])
    report=comparison.opportunity_calibration(rows)
    assert report["1"]["score/70-74"]["first_hits"]=={"stop":1}
    assert report["5"]["all"]["observed"]==0
    assert report["1"]["risk/pending"]["comparable_waits"]==0


@pytest.mark.parametrize("action",["WATCH","BUY"])
def test_opportunity_tracks_untriggered_names_without_faking_a_wait_fill(setup,action):
    _opportunity_archive(setup,dict(symbol="ABC",action=action,entry_review={"price":100}))
    now=_session_samples(setup,[100,105]).replace(hour=16)
    first=traces.path_report(setup,trial.settings(setup),now)["rows"][0]
    assert first["status"]=="observed" and first["action"]==action and first["immediate"]>0
    assert first["abandon_minus_now"]==-first["immediate"] and first["waited"] is None
    assert not traces.due_rechecks(setup,now)
    assert not traces._valid(dict(PLAN,study=True,watch_direction="above",prerequisite="bad"))
    assert not traces._valid(dict(PLAN,study=True,watch_expiry_days=21,prerequisite="bad"))

def test_scoped_alerts_preserve_primary_votes_and_zero_executable_caps(setup):
    from engine.analysis_reports import _study_section
    consensus = dict(votes=4, permission="allow_probe", sizing="blocked", blockers=["opportunity_score"],
                     probe_min=45, normal_min=70)
    voted = dict(plan_id="repair", consensus=consensus, opportunity_score=44,
                 evidence_quality=.6, upside_target=120, downside_stop=96)
    reminder = dict(PLAN, plan_id="trend", watch_direction="above", watch_trigger=117, prerequisite="confirm",
                    trigger_kind="reassess", needs_new_plan=True, fill_ceiling=103, net_ceiling=102.89,
                    recheck_conflict={"ref":"ma5","price":117,"net_ceiling":102.89},
                    consensus={"votes":0})
    row = dict(symbol="ABC", action="WATCH", plan_id="repair",target_weight=0, entry_review={"price":100},
               buy_consensus=consensus, plan_reviews=[voted, reminder], fact_check=dict(price=100,
               averages={"ma5":{"price":105,"relation":"below"}}, conflicts=["draft/ma5"],
               excluded=["high_52w"],news=dict(verified=0, dated=1,total=2),
               financials=dict(reports=2,degraded=True,gaps=["cash_flow_operating"])))
    _opportunity_archive(setup,row)
    record,_,_=next(traces._plans(setup,trial.settings(setup)))
    assert record["plans"][0]["votes"]==4 and record["plans"][0]["plan_id"]=="repair"
    assert record["hypotheses"][0]["max_buy_price"] is None
    start=_session_samples(setup,[100,118])
    [due]=traces.due_rechecks(setup,start+timedelta(minutes=6))
    assert due["plan_id"]=="trend" and due["needs_new_plan"]
    run=dict(cycle_id="audit",decisions=[row],research_policy={"plan_version":"opportunity-v4"},
             checkpoints={"research_debate":{"result":[dict(symbol="ABC",plans=[voted,reminder])]}})
    report="\n".join(_study_section(run,False))
    assert "4/4" in report and "0/4" in report and "原方案不可执行" in report
    assert "必要确认价超过报价上限 · ma5 117 > 102.89" in report
    assert "100 < MA5 105" in report and "draft/ma5" in report and "high_52w" in report
    assert "60%" in report and "未放行" in report and "理论成交上限 103" not in report
    assert "45 / 70" in report and "已披露财报 2" in report and "cash_flow_operating" in report
    voted["evidence_quality"]=None
    assert "Evidence —" in "\n".join(_study_section(run,True))
    voted["fill_ceiling"]=105
    row.update(action="BUY",max_buy_price=101,target_weight=.02)
    consensus.update(sizing="probe",blockers=[])
    report="\n".join(_study_section(run,False))
    assert "理论成交上限 105 · 复核后最高成交价 101" in report and "仅允许试探" in report
    assert report.count("复核后最高成交价")==1
