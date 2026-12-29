"""Selection memory from completed scheduled research, never from previews or pending orders."""
import json
import math
from datetime import datetime, timedelta

from engine.paths import runtime_dir
from engine.trading.sessions import exchange_time, quote_fresh


def _positive(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def recent_reviews(market):
    # Read newest first, bounding both I/O and memory on the small server.
    paths = (runtime_dir() / "analysis_runs").glob(f"????????T????-{market}-*.json")
    for path in sorted(paths, reverse=True)[:32]:
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(run, dict) and run.get("market") == market and not run.get("research_study"):
            # Keep only fields used by selection. Archived role evidence is much larger.
            cp = run.get("checkpoints") or {}
            screen = (cp.get("screening") or {}).get("result") or {}
            if not run.get("decisions"):
                run["decisions"] = ((cp.get("final_decision") or {}).get("result") or {}).get("decisions", [])
            run["checkpoints"] = {"screening":{"result":{k:screen[k] for k in
                ("candidates","watch_comparison") if k in screen}}}
            for field in ("agents","logs","report","screening"):
                run.pop(field,None)
            yield run


def review_history(runs, market, now):
    today = exchange_time(market, now).date()
    result = {}
    for run in runs:
        if run.get("research_study") or not run.get("scheduled_slot") or run.get("status") != "completed" or run.get("market") != market:
            continue
        try:
            stamp = datetime.fromisoformat(run["completed_at"])
            if not now - timedelta(days=7) <= stamp <= now:
                continue
        except (ValueError, KeyError, TypeError):
            continue
        age = (today - exchange_time(market, stamp).date()).days
        stages = run.get("checkpoints") or {}
        screen = (stages.get("screening") or {}).get("result") or {}
        final = (stages.get("final_decision") or {}).get("result") or {}
        rows = {x["symbol"]: x for x in screen.get("candidates", []) if isinstance(x, dict) and x.get("symbol")}
        for item in final.get("decisions") or run.get("decisions") or []:
            symbol = item.get("symbol")
            if not symbol:
                continue
            record = result.setdefault(symbol, {"today": 0, "recent": 0})
            if symbol in run.get("symbols", []):
                record["today" if age == 0 else "recent"] += 1
            if record.get("as_of", 0) >= stamp.timestamp():
                continue
            row = rows.get(symbol, {})
            record.update(as_of=stamp.timestamp(), action=item.get("action"), age=age,
                          price=_positive((item.get("entry_review") or {}).get("price")) or _positive(row.get("price")),
                          cycle=run.get("cycle_id"),
                          events=[e.get("event_id") for e in row.get("daily_events", []) if e.get("event_id")],
                          reason=str(item.get("reason") or "")[:220])
            expiry = _positive(item.get("watch_expiry_days"))
            record["watch"] = {}
            if item.get("action") == "WATCH" and expiry and age <= expiry:
                record["watch"] = {k: _positive(item.get(k)) for k in
                                   ("watch_trigger", "downside_stop", "upside_target", "max_buy_price")}
    return result


def rotation(row, prior):
    """A touched watch level requests new research. It never authorizes a fill."""
    price, old = _positive(row.get("price")), prior.get("price")
    watch = prior.get("watch") or {}
    trigger = watch.get("watch_trigger")
    crossed = bool(price and old and trigger and
                   (old > trigger >= price or old < trigger <= price) and
                   price > (watch.get("downside_stop") or 0) and
                   price < (watch.get("upside_target") or math.inf) and
                   price <= (watch.get("max_buy_price") or math.inf))
    new_event = any(e.get("association") == "company" and e.get("event_id")
                    and e["event_id"] not in prior.get("events", []) for e in row.get("daily_events", []))
    reason = ("watch_crossed" if crossed else "new_company_event" if new_event
              else "price_move" if price and old and abs(price / old - 1) >= .03 else "")
    if "review_signal" in row:
        if row["review_signal"]:
            reason = row["review_signal"]
        elif reason == "watch_crossed":
            reason = ""
    today = prior.get("today", 0)
    row["same_day_count"] = today
    row["repeat_penalty"] = 0 if reason else min(8, 2 * prior.get("recent", 0))
    row["recheck_reason"] = reason
    if today and (not reason or today >= 2):
        row["excluded_reason"] = "same_session_repeat"
    if prior:
        row["previous_review"] = {k: prior[k] for k in ("cycle", "action", "price", "watch", "reason")}


def holding_reviews(held, snapshots, history, market, now):
    result = {}
    for symbol in held:
        quote = (snapshots.get(symbol) or {}).get("realtime") or {}
        price = _positive(quote.get("price"))
        stamp = quote.get("time")
        prior = history.get(symbol) or {}
        result[symbol] = dict(price=price, time=stamp,
                              fresh=bool(price and quote_fresh(market, stamp, now)),
                              previous={k: prior[k] for k in ("cycle", "action", "reason") if k in prior})
    return result


def exit_reviews(now, held, recent, trades=None):
    """Reopen research once after a completed close recovers the exit reference."""
    from engine.screening.comparison import sessions_elapsed
    if trades is None:
        from engine.portfolio.account import account
        trades = account("us").get("tradeHistory", [])
    accepted, seen = {}, set(held)
    for trade in reversed(trades):
        code = trade.get("code")
        if not code or code in seen:
            continue
        seen.add(code)
        if trade.get("action") != "SELL" or not _positive(trade.get("price")):
            continue
        try:
            at = datetime.fromisoformat(trade["date"])
            age = sessions_elapsed(at, now)
        except (ValueError, KeyError, TypeError):
            continue
        if age is None or not 1 <= age <= 10:
            continue
        if not at.tzinfo:
            continue
        # The round that generated a sale completes after its own fill. Only a
        # subsequent decision counts as a recheck, in the same exchange clock.
        def already_reviewed(run):
            if not (run.get("status") == "completed" and run.get("scheduled_slot") and
                    not run.get("research_study") and code in run.get("symbols", [])):
                return False
            try:
                return datetime.fromisoformat(run.get("started_at") or run["completed_at"]) > at
            except (KeyError, TypeError, ValueError):
                return False
        if any(already_reviewed(run) for run in recent):
            continue
        accepted[code] = dict(exit_at=trade["date"], price=trade["price"], age=age,
                              source="protection" if "止损" in str(trade.get("note")) else "sale")
    return accepted


def add_rechecks(scored, metadata, history, active, exits, snapshots, now):
    from engine.screening.comparison import advance
    from engine.screening.daily_signals import issuer
    for row in scored:
        symbol = row["symbol"]
        quote = snapshots[symbol]["realtime"]
        row.update(discovery_group=metadata[symbol].get("discovery_group"),
                   issuer=issuer(symbol), review_signal="")
        if symbol in active:
            watch = advance(active[symbol], quote, now)
            if watch["state"] == "queued":
                row["watch_plan"] = watch
                row["review_signal"] = "watch_crossed"
                row["trigger_id"] = f'{watch["cycle"]}/{symbol}'
        if symbol in exits:
            event = exits[symbol]
            # Require a full session after sale; price alone only requests new research.
            if (event["age"] >= 2 and row["price"] >= event["price"] and
                    (_positive(row.get("prev_close")) or 0) >= event["price"]):
                row.update(review_signal="exit_recovered", exit_review=event,
                           trigger_id=f'{event["exit_at"]}/{symbol}')
