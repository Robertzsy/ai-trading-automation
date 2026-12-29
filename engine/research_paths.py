"""Price-only opportunity cost of waiting. No order creation or portfolio writes."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from engine.atomic_write import write_text_atomic
from engine.paths import runtime_dir
from engine.research_trial import settings
from engine.trading.prices import paper_fill_price
from engine.trading.sessions import close_time, in_session, quote_fresh

NY = ZoneInfo("America/New_York")
HORIZONS = (5, 20)
STUDY_HORIZONS = (1, 5, 10, 20)
OPPORTUNITY_VERSION = "opportunity-v4"
BUDGET = 1000
LIMIT = 24


def _days(day, count=20):
    days = []
    for i in range(1, 50):
        next_day = day + timedelta(days=i)
        if close_time("us", next_day):
            days.append(next_day)
            if len(days) == count:
                return days
    raise ValueError("A complete exchange calendar is required")


def _stamp(day, clock):
    return datetime.combine(day, datetime.strptime(clock, "%H:%M").time(), NY)


def _close(day):
    return _stamp(day, close_time("us", day))


def valid_price(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def archive(run, root, costs):
    if (run.get("market") != "us" or not run.get("scheduled_slot") or run.get("status") != "completed"
            or not run.get("completed_at") or not run.get("decisions")):
        return
    spec = settings(root)
    ready = datetime.fromisoformat(run["completed_at"]).astimezone(NY)
    if not spec or not spec["paths"] or not spec["start"] <= ready.date() < spec["end"]:
        return
    from engine.research_trial import protocol
    opportunity = (run.get("research_policy") or {}).get("plan_version") == OPPORTUNITY_VERSION
    plans, hypotheses = [], []
    for row in run["decisions"]:
        if (row.get("action") not in (("WATCH","BUY") if opportunity else ("WATCH",))
                or row.get("symbol") not in run.get("symbols", [])):
            continue
        plan = {k:row.get(k) for k in ("symbol","watch_direction","watch_trigger","watch_expiry_days",
                                       "max_buy_price","downside_stop","upside_target","prerequisite","trigger_kind","plan_id")}
        plan.update(origin=(row.get("entry_review") or {}).get("price"),
                    blockers=(row.get("buy_consensus") or {}).get("blockers", []))
        if opportunity:
            plan.update(study=True, action=row["action"], score=row.get("opportunity_score"),
                        quality=row.get("evidence_quality"), screened_out=bool(row.get("screening")),
                        votes=(row.get("buy_consensus") or {}).get("votes"),
                        permission=(row.get("buy_consensus") or {}).get("permission"),
                        needs_new_plan=bool(row.get("needs_new_plan") or row.get("trigger_kind") == "reassess"))
            if plan["needs_new_plan"]:
                plan["max_buy_price"] = None
        plans.append(plan)
        # An unselected hypothesis can have a valid alert. It is never a second
        # decision, an approved order, or a second observation for the stock.
        for card in row.get("plan_reviews") or []:
            item = {key:card.get(key) for key in ("plan_id", "watch_direction", "watch_trigger",
                    "watch_expiry_days", "downside_stop", "upside_target", "prerequisite", "needs_new_plan", "trigger_kind")}
            item.update(symbol=plan["symbol"], origin=plan["origin"], max_buy_price=None)
            if opportunity:
                if any(x not in ("not_ready","net_reward_risk","above_ceiling") for x in card.get("blockers",[])):
                    continue
                rebuild = bool(card.get("needs_new_plan") or card.get("trigger_kind") == "reassess")
                item.update(study=True, needs_new_plan=rebuild,
                            max_buy_price=None if rebuild else card.get("fill_ceiling"))
            if _valid(item):
                hypotheses.append(item)
    if not plans:
        return
    directory = root/"validation"/"watch-plans"
    directory.mkdir(parents=True, exist_ok=True)
    record = dict(cycle=run["cycle_id"], ready=ready.isoformat(), arm=run.get("research_study") or "regular",
                  plans=plans, protocol=protocol(run), hypotheses=hypotheses, costs={k:costs[k] for k in ("commission_rate","stamp_tax","stamp_tax_side",
                                                        "slippage","price_decimals","lot_size") if k in costs})
    path = directory/(run["cycle_id"]+".json")
    if not path.exists():
        write_text_atomic(path, json.dumps(record,ensure_ascii=False))


def _valid(plan):
    if plan.get("study"):
        trigger, origin = plan.get("watch_trigger"), plan.get("origin")
        if (not valid_price(trigger) or not valid_price(origin) or not valid_price(plan.get("watch_expiry_days"))
                or plan["watch_expiry_days"] > 20 or not valid_price(plan.get("downside_stop"))
                or not valid_price(plan.get("upside_target")) or not plan["downside_stop"] < origin < plan["upside_target"]
                or not plan.get("prerequisite")
                or not ((plan["watch_direction"]=="above" and trigger>origin)
                        or (plan["watch_direction"]=="below" and plan["downside_stop"]<trigger<origin))):
            return False
    return (plan["watch_direction"] in ("above","below") and valid_price(plan["watch_trigger"])
            and valid_price(plan["origin"]) and valid_price(plan["watch_expiry_days"])
            and int(plan["watch_expiry_days"]) == plan["watch_expiry_days"])


def _plans(root, spec):
    for p in sorted((root/"validation"/"watch-plans").glob("*.json")):
        record = json.loads(p.read_text(encoding="utf-8"))
        ready = datetime.fromisoformat(record["ready"]).astimezone(NY)
        if spec["start"] <= ready.date() < spec["end"]:
            yield record, ready, _days(ready.date())


def capture():
    """One bounded, isolated quote job per interval, independent of portfolio protection."""
    from engine.config import cfg
    from engine.trading.decision_execution import _fetch_prices
    from engine.trading.protection import execution_allowed

    now = datetime.now(timezone.utc)
    if not in_session("us", now):
        return
    root = runtime_dir()
    spec = settings(root)
    if not spec or not spec["paths"] or not execution_allowed("us") or cfg.trading.get("mode") != "paper":
        return
    symbols = sorted({p["symbol"] for record, ready, days in _plans(root,spec)
                      if ready < now < _close(days[-1]) for p in record["plans"] + record.get("hypotheses", [])
                      if _valid(p) or (p.get("study") and valid_price(p["origin"]))})
    if not symbols:
        return
    # Bound worst-case run time and distribute missed samples rather than cherry-pick names.
    offset = (int(now.timestamp() // 300) * LIMIT) % len(symbols)
    take = (symbols[offset:] + symbols[:offset])[:LIMIT]
    stamps = {}
    quotes, _, _ = _fetch_prices(take, market="us", timestamps=stamps)
    end = datetime.now(timezone.utc)
    ticks = {}
    for s, price in quotes.items():
        raw = str(stamps.get(s) or "")
        if not quote_fresh("us",raw,end) or not valid_price(price):
            continue
        q = datetime.strptime(raw,"%Y%m%d%H%M%S") if raw.isdigit() else datetime.fromisoformat(raw)
        if not q.tzinfo:
            q = q.replace(tzinfo=NY)
        if q <= end:
            ticks[s] = [q.isoformat(),price]
    folder = root/"validation"/"watch-quotes"
    folder.mkdir(exist_ok=True,parents=True)
    with (folder/f"{now.astimezone(NY):%Y%m%d}.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(dict(at=end.isoformat(), requested=len(take), active=len(symbols), ticks=ticks))+"\n")


def _amount(price, side, costs):
    rate = float(costs.get("commission_rate") or 0)
    if costs.get("stamp_tax_side") in (side.lower(), "both"):
        rate += float(costs.get("stamp_tax") or 0)
    return paper_fill_price(price,side,costs) * (1+rate if side=="BUY" else 1-rate)


def evaluate(plan, ready, days, ticks, now, costs):
    """Same fixed terminal mark for both price paths. Never infer a crossing in a gap."""
    alert = _valid(plan)
    if not alert and not (plan.get("study") and valid_price(plan.get("origin"))):
        return dict(status="unspecified")
    if now < _close(days[-1]):
        return dict(status="pending")
    today = ready.astimezone(NY).date()
    expected = list(days)
    if in_session("us",ready) and (_close(today)-ready).total_seconds()>600:
        expected.insert(0,today)
    by_day = defaultdict(dict)
    for when, px in ticks:
        local = when.astimezone(NY)
        if ready < when <= now and in_session("us",when) and valid_price(px):
            by_day[local.date()].setdefault(local,px)
    samples = []
    for day in expected:
        points = sorted(by_day[day].items())
        if not points:
            return dict(status="missing_quotes", gap=str(day))
        times = [max(_stamp(day,"09:30"),ready),*(t for t,_ in points),_close(day)]
        if any((b-a).total_seconds() > 630 for a,b in zip(times,times[1:])):
            return dict(status="missing_quotes", gap=str(day))
        samples.extend(points)
    stop, cap, target = (plan[k] for k in ("downside_stop","max_buy_price","upside_target"))
    valid_limits = (all(valid_price(n) for n in (stop,cap,target)) and stop < cap < target
                    and target-cap >= 1.5*(cap-stop))
    if plan.get("study") and all(valid_price(n) for n in (stop,cap,target)):
        exit_stop,exit_target = (_amount(x,"SELL",costs) for x in (stop,target))
        valid_limits = (not plan.get("needs_new_plan") and exit_stop < cap < exit_target
                        and exit_target-cap+1e-9 >= 1.5*(cap-exit_stop))
    lot = int(costs.get("lot_size") or 1)
    def change(px):
        paid = _amount(px,"BUY",costs)
        shares = math.floor(BUDGET/(paid*lot))*lot
        return shares*(_amount(samples[-1][1],"SELL",costs)-paid)/BUDGET if shares else None

    start = samples[0][1]
    immediate = change(start)
    if immediate is None:
        return dict(status="budget_too_small")
    result = dict(status="observed", immediate=immediate, cash=0, waited=0.,
                  immediate_in_range=valid_limits and stop < start and paper_fill_price(start,"BUY",costs) <= cap,
                  crossed=False, wait_in_range=False, outcome="not_triggered")
    if plan.get("study"):
        # These are sampled paths, never assumed intrabar fills. Keep terminal
        # marks separate from the first observed stop/target event.
        def path(first):
            prices=[p for t,p in samples if t>=first]
            hit=next(((t,p) for t,p in samples if t>=first and
                      ((valid_price(stop) and p<=stop) or (valid_price(target) and p>=target))),None)
            return dict(first_hit=("stop" if valid_price(stop) and hit[1]<=stop else "target") if hit else None,
                        hit_at=hit[0].isoformat() if hit else None,
                        max_adverse=min(prices)/prices[0]-1, max_favorable=max(prices)/prices[0]-1)
        result.update(immediate_path=path(samples[0][0]), abandon_minus_now=-immediate,
                      price_only_wait=None, price_only_delta=None)
        if not alert:
            result.update(outcome="no_trigger",wait_minus_now=None,waited=None)
            return result
    prior, threshold = plan["origin"], plan["watch_trigger"]
    for t,px in samples:
        if t.date() > days[min(int(plan["watch_expiry_days"]),len(days))-1]:
            if result["outcome"] != "invalidated":
                result["outcome"] = "expired"
            break
        crossed = prior < threshold <= px if plan["watch_direction"]=="above" else prior > threshold >= px
        if (valid_price(stop) and px <= stop) or (valid_price(target) and px >= target):
            result["outcome"] = "invalidated"
            if plan["watch_direction"] == "above" and valid_price(target) and threshold >= target and px >= target:
                result["needs_new_target"] = True
                if not crossed and px < threshold:
                    # Preserve the higher alert even if the old target was touched on an earlier tick.
                    prior = px
                    continue
                if crossed:
                    result.update(crossed=True, trigger_at=t.isoformat(), trigger_price=px)
            break
        prior = px
        if not crossed:
            continue
        result.update(crossed=True, trigger_at=t.isoformat(), trigger_price=px)
        if plan.get("study"):
            result.update(trigger_path=path(t),trigger_mark=change(px))
        if not valid_limits or paper_fill_price(px,"BUY",costs) > cap:
            result["outcome"] = "outside_limits"
        elif plan.get("prerequisite"):
            result["outcome"] = "requires_confirmation"
        else:
            value = change(px)
            if value is None:
                return dict(status="budget_too_small")
            result.update(outcome="price_eligible", wait_in_range=True, waited=value)
        break
    result["wait_minus_now"] = result["waited"]-immediate
    if plan.get("study") and result["outcome"] not in ("outside_limits","invalidated"):
        # Counterfactual using the price condition only. Pending evidence and
        # a subsequent approval cannot be inferred from a tick.
        price_only=result.get("trigger_mark",0.)
        if price_only is not None:
            result.update(price_only_wait=price_only,price_only_delta=price_only-immediate)
    if plan.get("study") and result["outcome"] in ("requires_confirmation","outside_limits","invalidated"):
        # No evidence of a fresh approval. Never score that case as a trade or as cash.
        result.update(waited=None,wait_minus_now=None)
    return result


def _observations(root,spec,now):
    ticks = defaultdict(list)
    for path in sorted((root/"validation"/"watch-quotes").glob("*.jsonl")):
        if path.stem < spec["start"].strftime("%Y%m%d"):
            continue
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if datetime.fromisoformat(record["at"]) > now:
                    continue
                for symbol,(t,px) in record["ticks"].items():
                    ticks[symbol].append((datetime.fromisoformat(t),px))
    return ticks


def due_rechecks(root, now):
    """One fresh review at a later treatment slot, never a standing order.

    Use only observations known by admission. A later reviewed plan supersedes
    every earlier hypothesis for this name, even if its new action is to pass.
    """
    spec = settings(root)
    if not spec or not spec["paths"] or not spec["start"] <= now.astimezone(NY).date() < spec["end"]:
        return []
    ticks = _observations(root,spec,now)
    latest = {}
    for record, ready, days in _plans(root,spec):
        if ready>=now or not record.get("protocol","").startswith(OPPORTUNITY_VERSION+"-"):
            continue
        for plan in record["plans"]:
            s=plan["symbol"]
            if s not in latest or latest[s][0]<ready:
                latest[s]=(ready,record,days,plan)
    due=[]
    for symbol,(ready,record,days,main) in latest.items():
        if main.get("action")!="WATCH":
            continue
        cards=[p for p in record.get("hypotheses",[]) if p["symbol"]==symbol] or [main]
        # Prefer actionable price ranges if multiple alerts fired at this check.
        cards.sort(key=lambda p: bool(p.get("needs_new_plan")))
        for p in cards:
            if not _valid(p) or now>_close(days[int(p["watch_expiry_days"])-1]):
                continue
            observations=sorted((t,px) for t,px in ticks[symbol] if ready<t<=now and valid_price(px) and in_session("us",t))
            if any(px<=p["downside_stop"] for _,px in observations):
                continue
            crossed=next(((t,px) for t,px in observations if
                          (px>=p["watch_trigger"] if p["watch_direction"]=="above" else px<=p["watch_trigger"])),None)
            if not crossed:
                continue
            t,px=crossed
            cap=p.get("max_buy_price")
            rebuild=(p.get("needs_new_plan") or not valid_price(cap) or
                     paper_fill_price(px,"BUY",record["costs"])>cap or
                     any(price>=p["upside_target"] for _,price in observations))
            due.append(dict(symbol=symbol,cycle=record["cycle"],plan_id=p.get("plan_id"),
                            at=t.isoformat(),price=px,needs_new_plan=bool(rebuild)))
            break
    return sorted(due,key=lambda x:(x["at"],x["symbol"]))


def path_report(root,spec,now):
    ticks = _observations(root,spec,now)
    results, alerts, seen = [], [], set()
    for run, ready, days in _plans(root,spec):
        for p in run["plans"]:
            key = (run.get("protocol",run["arm"]),ready.date(),p["symbol"])
            if key in seen:
                continue
            seen.add(key)
            for n in STUDY_HORIZONS if p.get("study") else HORIZONS:
                result = evaluate(p,ready,days[:n],ticks[p["symbol"]],now,run["costs"])
                results.append(dict(cycle=run["cycle"],symbol=p["symbol"],arm=run["arm"],horizon=n,
                                    protocol=run.get("protocol",run["arm"]),day=str(ready.date()),
                                    **{k:p.get(k) for k in ("action","score","quality","permission","votes","screened_out")},
                                    **result))
        for p in run.get("hypotheses", []):
            key = (run["protocol"], ready.date(), p["symbol"], p["plan_id"])
            if key in seen:
                continue
            seen.add(key)
            for n in STUDY_HORIZONS if p.get("study") else HORIZONS:
                outcome = evaluate(p, ready, days[:n], ticks[p["symbol"]], now, run["costs"])
                alerts.append(dict(cycle=run["cycle"], symbol=p["symbol"], protocol=run["protocol"],
                                   plan_id=p["plan_id"], horizon=n, status=outcome["status"],
                                   crossed=outcome.get("crossed"), trigger_at=outcome.get("trigger_at"),
                                   needs_new_plan=p.get("needs_new_plan") or bool(outcome.get("needs_new_target"))))
    return dict(budget=BUDGET, price_only=True, rows=results, hypothesis_alerts=alerts)
