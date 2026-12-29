"""US paper-only, preassigned comparisons. Reporting never invokes the workflow."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from statistics import fmean

from engine.research_evaluation import NY, _phase, _recent, audit_books
from engine.research_paths import OPPORTUNITY_VERSION, STUDY_HORIZONS, path_report
from engine.research_trial import ARMS, guard, sample, settings, trial_runs

ROLES = ("fundamentals_analyst", "technical_analyst", "news_analyst", "sentiment_analyst")


def mean(values):
    return fmean(values) if values else None


def opportunity_calibration(rows):
    """Descriptive diagnostics only. Never feed realized prices back into prompts."""
    report = {}
    for n in STUDY_HORIZONS:
        cohort = [r for r in rows if r["horizon"] == n]
        groups = defaultdict(list)
        for r in cohort:
            s = r.get("score")
            band = ("filtered" if r.get("screened_out") else "unscored" if s is None else
                    "<65" if s < 65 else "65-69" if s < 70 else "70-74" if s < 75 else "75+")
            for key in ("all", "score/"+band, "action/"+str(r.get("action")),
                        "votes/"+str(r.get("votes")), "risk/"+str(r.get("permission"))):
                groups[key].append(r)
        report[str(n)] = stats = {}
        for key, group in groups.items():
            obs = [r for r in group if r["status"]=="observed"]
            deltas = [r["wait_minus_now"] for r in obs if r.get("wait_minus_now") is not None]
            price_deltas = [r["price_only_delta"] for r in obs if r.get("price_only_delta") is not None]
            stats[key] = dict(status=dict(Counter(r["status"] for r in group)),
                observed=len(obs), days=len({r["day"] for r in obs}),
                immediate=mean([r["immediate"] for r in obs]),
                profitable=mean([r["immediate"]>0 for r in obs]),
                first_hits=dict(Counter(r["immediate_path"]["first_hit"] or "none" for r in obs)),
                triggered=sum(r["crossed"] for r in obs), comparable_waits=len(deltas),
                price_only_n=len(price_deltas), price_only_delta=mean(price_deltas),
                wait_minus_now=mean(deltas), abandon_minus_now=mean([-r["immediate"] for r in obs]))
    return report


def _bounds(spec, now):
    return (datetime.combine(spec["start"],datetime.min.time(),NY).astimezone(timezone.utc).isoformat(),
            min(now,datetime.combine(spec["end"],datetime.min.time(),NY)).astimezone(timezone.utc).isoformat())


def _distribution(values):
    available = [v for v in values if v is not None]
    return dict(n=len(values), observed=len(available), mean_excess=mean(available),
                beat_spy=mean([v>0 for v in available]))


def ranking(db, bounds):
    """Same screening id, equal weight within each group, equal weight across complete pairs."""
    groups = defaultdict(lambda:defaultdict(list))
    counts = defaultdict(Counter)
    for key, symbol, selected, raw, horizon, excess in db.execute("""
        WITH h(n) AS (VALUES(5),(20))
        SELECT o.event_id,o.symbol,o.category,o.details,h.n,r.excess_return
        FROM observations o CROSS JOIN h
        LEFT JOIN outcomes r ON r.observation_id=o.id AND r.horizon=h.n
        WHERE o.market='us' AND o.stage='screening' AND o.scored=1 AND o.at>=? AND o.at<?
        AND json_extract(o.details,'$.study_selected') IS NOT NULL ORDER BY o.at,o.symbol""", bounds):
        item = json.loads(raw)
        arms = []
        if selected=="selected":
            arms.append("v4")
        if item["study_selected"]:
            arms.append("opportunity-v1")
        if (not arms and (item.get("factor_score") or 0)>=55 and (item.get("research_score") or 0)>=55):
            arms.append("qualified_rest")
        for arm in arms:
            groups[horizon,key][arm].append(excess)
            if horizon==5:
                counts[arm,"symbols"][symbol] += 1
                if item.get("industry"):
                    counts[arm,"industries"][item["industry"]] += 1
    result = {}
    for horizon in (5,20):
        frames = [v for (h,_),v in groups.items() if h==horizon]
        summary = {}
        for arm in ("v4","opportunity-v1","qualified_rest"):
            symbols = counts[arm,"symbols"]
            industries = counts[arm,"industries"]
            values = [v for f in frames for v in f.get(arm,[])]
            summary[arm] = dict(**_distribution(values), unique_symbols=len(symbols),
                                repeat_share=1-len(symbols)/sum(symbols.values()) if symbols else None,
                                largest_industry_share=max(industries.values())/sum(industries.values()) if industries else None,
                                classified=sum(industries.values()))
        for other in ("opportunity-v1","qualified_rest"):
            pairs = [(fmean(f["v4"]),fmean(f[other])) for f in frames if f.get("v4") and f.get(other)
                     and None not in f["v4"] and None not in f[other]]
            summary[other].update(matched_rounds=len(pairs), minus_v4=mean([b-a for a,b in pairs]))
        result[str(horizon)] = summary
    return result


def _band(score):
    if type(score) not in (int,float) or not 0<=score<=1:
        return "missing"
    return "<60" if score<.6 else "60-74" if score<.75 else "75+"


def _group(rows):
    return [{"group":key, **_distribution(values)} for key,values in sorted(rows.items())]


def exits(db, bounds):
    """After-sale direction from next open. Keep model suggestions separate from settled fills."""
    events = list(db.execute("""
        WITH h(n) AS (VALUES(5),(20))
        SELECT o.event_id,o.symbol,o.stage,o.details,h.n,r.price_return
        FROM observations o CROSS JOIN h
        LEFT JOIN outcomes r ON r.observation_id=o.id AND r.horizon=h.n
        WHERE o.market='us' AND o.at>=? AND o.at<? AND o.category='SELL'
          AND o.stage IN ('research','paper_fill') ORDER BY o.at,o.id""",bounds))
    fills = {(json.loads(d).get("receipt"),s) for _,s,stage,d,_,_ in events if stage=="paper_fill"}
    suggestions = {(key,s) for key,s,stage,_,_,_ in events if stage=="research"}
    result = defaultdict(lambda:dict(records=0,observed=0,avoided_downside=0.,missed_upside=0.,fees=0.))
    for key,s,stage,raw,h,r in events:
        item = json.loads(raw)
        if stage=="research":
            if (key,s) in fills:
                continue
            category = "unmatched_suggestion"
        else:
            receipt = str(item.get("receipt") or "")
            category = ("protective" if receipt.startswith("protect-") else
                        "model" if (receipt,s) in suggestions else "other_fill")
        stats=result[f"{category}/{h}"]
        stats["records"]+=1
        fees=item.get("fees") or {}
        stats["fees"]+=float((fees.get("total") if isinstance(fees,dict) else fees) or 0)
        if r is not None:
            stats["observed"]+=1
            stats["avoided_downside"]+=max(-r,0.)
            stats["missed_upside"]+=max(r,0.)
    for stats in result.values():
        for key in ("avoided_downside","missed_upside"):
            stats[key]=stats[key]/stats["observed"] if stats["observed"] else None
    return dict(result)


def cumulative_books(root,spec,now):
    """Start the two books once, across weeks. Exclude experimental close and manual decisions."""
    regular = {}
    for run in _recent(root/"analysis_runs","????????T????-us-*.json",spec["start"]):
        if not run.get("scheduled_slot") or run.get("research_study") or not run.get("started_at"):
            continue
        started = datetime.fromisoformat(run["started_at"])
        if started<=now and spec["start"]<=started.astimezone(NY).date()<spec["end"]:
            regular[run["cycle_id"]]={k:run[k] for k in ("status","decisions","decision_fingerprint") if k in run}
            regular[run["cycle_id"]]["checkpoints"]={"final_decision":{
                "completed_at":run.get("checkpoints",{}).get("final_decision",{}).get("completed_at")}}
    return audit_books(root,regular,spec["start"],now)


def compare(db, root, now):
    spec = settings(root)
    if not spec:
        return None
    bounds = _bounds(spec,now)
    outcomes = {(key,s,h):(v,status) for key,s,h,v,status in db.execute("""
        SELECT o.event_id,o.symbol,r.horizon,r.excess_return,r.status FROM observations o
        JOIN outcomes r ON r.observation_id=o.id
        WHERE o.market='us' AND o.stage='close_study' AND o.at>=? AND o.at<?""",bounds)}
    samples, cohorts = [], {k:[] for k in ARMS}
    for run in trial_runs(root,spec):
        if datetime.fromisoformat(run["started_at"])>now:
            continue
        info = sample(run)
        samples.append(info)
        if info["incident"] or run["status"]!="completed":
            continue
        base = {x["symbol"]:x["analyses"] for x in _phase(run,"base_research",[])}
        debate = {x["symbol"]:x for x in _phase(run,"research_debate",[])}
        decisions = {x["symbol"]:x for x in run.get("decisions") or []}
        for s in run["symbols"]:
            item = decisions.get(s,{})
            judged = item.get("buy_consensus") or {}
            rows = {x["role"]:x for x in base.get(s,[]) if x.get("role")}
            manager = debate.get(s,{}).get("manager") or {}
            cohorts[info["arm"]].append(dict(day=info["day"], week=run["close_trial"]["week"], symbol=s,
                key=info["cycle"], protocol=info["protocol"], action=item.get("action") or "missing",
                fully_covered=len(rows)==4, plans=item.get("plan_reviews") or [],
                votes=judged.get("votes"), first=judged.get("first_blocker"),
                alternatives=bool((debate.get(s,{}).get("trader") or {}).get("alternatives")),
                directions={k:(rows.get(k,{}).get("stance","missing"),_band(rows.get(k,{}).get("confidence")))
                            for k in ROLES} | {"manager":(manager.get("direction","missing"),_band(manager.get("confidence")))},
                action_confidence=_band(item.get("confidence"))))
    groups, protocols = {}, {}
    subsets = [("arm", arm, rows) for arm, rows in cohorts.items()]
    for version in sorted({s["protocol"] for s in samples}):
        subsets.append(("protocol", version, [r for cohort in cohorts.values() for r in cohort if r["protocol"]==version]))
    for field, arm, rows in subsets:
        slots = [s for s in samples if s[field]==arm]
        n = sum(x["symbols"] for x in slots)
        profile = dict(assigned=len(slots),completed=sum(s["status"]=="completed" for s in slots),
                       tokens=sum(x["tokens"] for x in slots), retries=sum(x["retry"] for x in slots),
                       decisions=len(rows), stocks=len({x["symbol"] for x in rows}),
                       days=len({x["day"] for x in rows}), four_alternatives=sum(x["alternatives"] for x in rows),
                       blockers=dict(Counter(x["first"] for x in rows if x["first"])), horizons={})
        profile["unit"]=profile["tokens"]/n if n else None
        plans = [p for r in rows for p in r["plans"]]
        profile["plan_checks"] = dict(
            complete_base=sum(r["fully_covered"] for r in rows), two_plans=sum(len(r["plans"]) == 2 for r in rows),
            complete_ballots=sum(all((p.get("consensus") or {}).get("actions", {}).get(k)
                                     for k in ("trader", "draft", "risk", "final")) for p in plans),
            assessed=len(plans), eligible=sum(bool(p.get("eligible")) for p in plans),
            requires_replan=sum(bool(p.get("needs_new_plan")) for p in plans),
            votes=dict(Counter(str((p.get("consensus") or {}).get("votes")) for p in plans)),
            blockers=dict(Counter(b for p in plans for b in
                                  dict.fromkeys([*(p.get("blockers") or []),
                                                 *((p.get("consensus") or {}).get("blockers") or [])]))))
        for h in (1,5,20):
            by_action,by_view,by_votes,by_week,by_conf = (defaultdict(list) for _ in range(5))
            missing = 0
            mature = []
            for row in rows:
                v,status = outcomes.get((row["key"],row["symbol"],h),(None,None))
                missing += int(status=="missing_price")
                if v is not None:
                    mature.append((row["day"],row["symbol"],v))
                by_action[row["action"]].append(v)
                by_week[str(row["week"])].append(v)
                by_conf[row["action"]+"/"+row["action_confidence"]].append(v)
                by_votes[str(row["votes"]) if row["votes"] is not None else "missing"].append(v)
                for role,(stance,score) in row["directions"].items():
                    by_view["/".join([role,stance,score])].append(v)
            top = Counter(s for _,s,_ in mature).most_common(1)
            days = defaultdict(list)
            for d,_,v in mature:
                days[d].append(v)
            profile["horizons"][str(h)] = dict(observed=len(mature), missing=missing,
                pending=len(rows)-missing-len(mature), observed_days=len(days),
                equal_day_excess=mean([fmean(v) for v in days.values()]),
                without_most_frequent=mean([v for _,s,v in mature if s!=top[0][0]]),
                actions=_group(by_action), views=_group(by_view), votes=_group(by_votes),
                by_week=_group(by_week), action_confidence=_group(by_conf))
        (groups if field == "arm" else protocols)[arm]=profile
    paths = path_report(root,spec,now)
    for version, profile in protocols.items():
        profile["hypothesis_alerts"] = {}
        study = version.startswith(OPPORTUNITY_VERSION+"-")
        if study:
            profile["calibration"] = opportunity_calibration([r for r in paths["rows"] if r["protocol"]==version])
        for h in STUDY_HORIZONS if study else (5, 20):
            checks = [r for r in paths.get("hypothesis_alerts", []) if r["protocol"] == version and r["horizon"] == h]
            triggered = [r for r in checks if r["crossed"]]
            profile["hypothesis_alerts"][str(h)] = dict(status=dict(Counter(r["status"] for r in checks)),
                crossed=len(triggered), requires_replan=sum(bool(r["needs_new_plan"]) for r in triggered))
    for arm in (*ARMS,"regular"):
        bucket = {}
        for h in (5,20):
            all_rows = [r for r in paths["rows"] if r["arm"]==arm and r["horizon"]==h]
            valid = [r for r in all_rows if r["status"]=="observed"]
            comparable = [r for r in valid if r["wait_minus_now"] is not None]
            bucket[str(h)] = dict(status=dict(Counter(r["status"] for r in all_rows)),
                observed=len(valid), outcomes=dict(Counter(r["outcome"] for r in valid)),
                trigger_rate=mean([r["crossed"] for r in valid]),
                eligible_given_trigger=mean([r["wait_in_range"] for r in valid if r["crossed"]]),
                comparable=len(comparable), wait_minus_now=mean([r["wait_minus_now"] for r in comparable]),
                avoided_loss=sum(r["wait_minus_now"]>0 for r in comparable),
                opportunity_cost=sum(r["wait_minus_now"]<0 for r in comparable))
        paths[arm]=bucket
    reason = guard(samples,spec)
    assessed = [groups[k]["horizons"]["20"] for k in ARMS]
    sufficient = not reason and sum(a["observed_days"] for a in assessed)>=20 and all(a["observed"]>=30 for a in assessed)
    return dict(as_of=now.isoformat(), first_day=str(spec["start"]), end_exclusive=str(spec["end"]),
                exits=exits(db,bounds), cumulative_books=cumulative_books(root,spec,now),
                paused=reason, baseline=spec["baseline"], samples=samples, arms=groups, protocols=protocols,
                enough_for_first_review=sufficient, ranking=ranking(db,bounds), price_paths=paths)
