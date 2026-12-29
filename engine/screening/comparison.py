"""Read-only US screening comparisons. Only completed scheduled snapshots advance a plan."""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta

from engine.trading.sessions import close_time, exchange_time, quote_fresh
from engine.trading.exchange_days import CALENDARS


def _number(value):
    return value if type(value) in (float, int) and math.isfinite(value) and value > 0 else None


def _instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo else None
    except (ValueError, TypeError):
        return None


def _quote_time(value, now):
    raw = str(value or "")
    if not quote_fresh("us", raw, now):
        return None
    stamp = datetime.strptime(raw, "%Y%m%d%H%M%S") if raw.isdigit() else datetime.fromisoformat(raw)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=exchange_time("us", now).tzinfo)


def sessions_elapsed(start, end):
    """Signal day is day zero. A Friday plan with TTL=1 remains valid through the next session."""
    day, last = (exchange_time("us", t).date() for t in (start, end))
    table = CALENDARS["us"]
    if not table["start"] <= day.isoformat() <= last.isoformat() <= table["end"]:
        return None
    return sum(bool(close_time("us", day + timedelta(days=i))) for i in range(1, (last - day).days + 1))


def new_plan(row, cycle, at):
    context = row.get("entry_review") or {}
    plan = {k: row.get(k) for k in ("symbol", "watch_direction", "watch_expiry_days", "watch_trigger",
                                   "prerequisite", "invalidation", "downside_stop", "upside_target", "max_buy_price")}
    plan.update(cycle=cycle, start=at, state="watching", last_price=_number(context.get("price")),
                last_quote=context.get("time"))
    ttl = _number(plan["watch_expiry_days"])
    if (not _instant(at) or not ttl or int(ttl) != ttl or not _number(plan["watch_trigger"])
            or plan["watch_direction"] not in ("above", "below")):
        plan["state"] = "unspecified"
    return plan


def advance(plan, quote, now):
    """A timestamped crossing queues research, even when an old execution cap is exceeded."""
    row = dict(plan)
    if row["state"] not in ("watching", "queued"):
        return row
    start = _instant(row["start"])
    age = sessions_elapsed(start, now) if start and now >= start else None
    if age is None:
        return dict(row, state="unspecified")
    row["remaining"] = row["watch_expiry_days"] - age
    if row["remaining"] < 0:
        return dict(row, state="expired")
    price = _number(quote.get("price"))
    stamp = _quote_time(quote.get("time"), now)
    if not price or not stamp or stamp <= start or stamp <= (_instant(row.get("last_sample")) or start):
        return row
    old, trigger = row["last_price"], row["watch_trigger"]
    row.update(last_price=price, last_sample=stamp.isoformat())
    above = row["watch_direction"] == "above"
    if old and row["state"] == "watching" and (old < trigger <= price if above else old > trigger >= price):
        row.update(state="queued", crossed_at=stamp.isoformat(), crossed_price=price, reason="watch_crossed")
    row["over_ceiling"] = price > (_number(row.get("max_buy_price")) or math.inf)
    if price <= (_number(row.get("downside_stop")) or 0):
        return dict(row, state="invalidated", reason="below_stop")
    target = _number(row.get("upside_target")) or math.inf
    if above and trigger >= target and (price >= target or row.get("original_plan_invalid")):
        # A price alert can be valid after the old entry thesis has expired.
        return dict(row, needs_new_target=True, original_plan_invalid=True)
    if price >= target:
        return dict(row, state="invalidated", reason="target_reached")
    return row


def _screen(run):
    return ((run.get("checkpoints") or {}).get("screening") or {}).get("result") or {}


def open_plans(runs, now):
    """Roll forward only saved checkpoints. Previews and a failed/repeated attempt cannot consume a trigger."""
    prior = {}
    # Runs arrive newest first. Retain the long-lived plan within each new checkpoint.
    for run in runs:
        if (not run.get("scheduled_slot") or run.get("market") != "us" or run.get("status") != "completed"
                or run.get("research_study") or not _instant(run.get("completed_at")) or _instant(run["completed_at"]) > now):
            continue
        for row in run.get("decisions", []):
            symbol = row.get("symbol")
            if symbol in prior or symbol not in run.get("symbols", []):
                continue
            prior[symbol] = new_plan(row, run["cycle_id"], run["completed_at"]) if (
                row.get("action") == "WATCH" and row.get("watch_trigger")) else None
        saved = _screen(run).get("watch_comparison")
        if saved is not None:
            for symbol, plan in saved.items():
                if plan.get("state") in ("watching", "queued"):
                    prior.setdefault(symbol, plan)
            break
    return {k: v for k, v in prior.items() if v}


def compare_watches(runs, snapshots, candidates, selected, now):
    plans = {}
    reasons = {x["symbol"]: x.get("excluded_reason") for x in candidates}
    for symbol, plan in open_plans(runs, now).items():
        quote = (snapshots.get(symbol) or {}).get("realtime") or {}
        row = advance(plan, quote, now)
        if row["state"] == "queued":
            row["disposition"] = ("selected" if symbol in selected else reasons.get(symbol)
                                  or ("capacity_or_rank" if symbol in reasons else "outside_scored_shortlist"))
        plans[symbol] = row
    return plans


def thesis(row, profile):
    """Conservative tie-break experiment. Never change either quality floor."""
    events = [e for e in row.get("daily_events", []) if e.get("association") == "company"]
    direct = [e for e in events if e.get("direction") == "positive"]
    earnings = any(e.get("event_type") == "earnings" for e in direct)
    risks = [e.get("event_id") for e in events if e.get("direction") == "negative"]
    change, extension = row.get("change_pct"), row.get("ma20_extension_pct")
    tags = []
    if earnings:
        tags.append("earnings_event")
    if direct:
        tags.append("company_event")
    if isinstance(extension, (float, int)) and isinstance(change, (float, int)) and extension > 0:
        tags.append("trend" if change > 0 else "pullback")
    bonus = {"conservative": 2 * earnings, "neutral": int(bool(direct)) + int("trend" in tags),
             "aggressive": 2 * int(bool(direct)) + int("trend" in tags)}.get(profile, 0)
    return dict(types=tags or ["unknown"], change=direct[0].get("event_id") if direct else change,
                risk=risks[0] if risks else row.get("daily_risk_pct"),
                revisit="event_update" if events else "new_quote", bonus=bonus)


def probe_research(held, runs, candidates):
    """New evidence may occupy one shadow slot. A held position is never sent to the broker here."""
    potential, resolved = {}, set()
    by_symbol = {row["symbol"]: row for row in candidates}
    for run in runs:
        if not run.get("scheduled_slot") or run.get("status") != "completed" or run.get("research_study") or run.get("market") != "us":
            continue
        decisions = {d["symbol"]: d for d in run.get("decisions") or []}
        for fill in (run.get("execution") or {}).get("fills", []):
            symbol = fill.get("code") or fill.get("symbol")
            if symbol not in held or symbol in resolved:
                continue
            resolved.add(symbol)
            row = decisions.get(symbol) or {}
            if (fill.get("action") != "BUY" or row.get("action") != "BUY"
                    or (row.get("buy_consensus") or {}).get("votes") != 3):
                continue
            old = {e.get("event_id") for r in _screen(run).get("candidates", []) if r.get("symbol") == symbol
                   for e in r.get("daily_events", [])}
            new = [e["event_id"] for e in by_symbol.get(symbol, {}).get("daily_events", [])
                   if e.get("association") == "company" and e.get("event_id") and e["event_id"] not in old]
            if new:
                potential[symbol] = {"source":run["cycle_id"],"new_evidence":new,"requires_votes":4}
    return potential


def comparison(audit, scored, daily, snapshots, runs, history, held, now, profile):
    """Only annotate the audit. Reuse v4 diversity, correlation and daily limits on copies."""
    from engine.screening.daily_signals import rank_and_select

    plans = {}
    if os.getenv("ATA_WATCH_COMPARISON", "1") == "1":
        plans = compare_watches(runs, snapshots, audit["candidates"], audit["research_symbols"], now)
        audit["watch_comparison"] = plans
    if os.getenv("ATA_RANK_COMPARISON", "1") != "1":
        return
    from engine.screening.daily_signals import signals_for
    tags = {r["symbol"]: thesis(dict(r, **signals_for(r, daily, "us")), profile) for r in scored}
    probes = probe_research(held, runs, audit["candidates"]) if os.getenv("ATA_PROBE_COMPARISON","1") == "1" else {}
    priorities = {s: row["bonus"] for s, row in tags.items()}
    study_history = {s: {**prior, "watch": {}} for s, prior in history.items()}
    queue = {s for s, plan in plans.items() if plan["state"] == "queued"}
    rows, picks = rank_and_select(scored, daily, "us", snapshots=snapshots, limit=4, minimum_score=55,
                                  history=study_history, held=set(held)-set(probes), study=(queue, priorities))
    audit["rank_comparison"] = {"profile": profile, "selected": [x["symbol"] for x in picks],
                                 "version": "opportunity-v1", "probe_research": probes,
                                 "candidates": {r["symbol"]: {**tags[r["symbol"]],
                                                 "rank": i, "excluded": r.get("excluded_reason"),
                                                 "repeat_penalty": r.get("repeat_penalty", 0)}
                                                for i, r in enumerate(rows, 1)}}
