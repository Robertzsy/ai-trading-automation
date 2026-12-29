"""Offline US paper research comparisons. No broker, scheduler or submission capability."""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from engine.trading.sessions import in_session, quote_fresh
from engine.trading.risk import build_orders
from engine.trading.prices import paper_fill_price

NY = ZoneInfo("America/New_York")


def _phase(run, name, default):
    return ((run.get("checkpoints") or {}).get(name) or {}).get("result") or default


def _index(rows):
    return {x.get("symbol"): x for x in rows if isinstance(x, dict)}


def research_rows(run):
    """Preserve pre-normalization WATCH records and never invent historical ballots."""
    base = _index(_phase(run, "base_research", []))
    debates = _index(_phase(run, "research_debate", []))
    final = _phase(run, "final_decision", {})
    rows = _index(final.get("decisions") or run.get("decisions") or [])
    fills = (run.get("execution") or {}).get("fills", [])
    for s in run.get("symbols") or []:
        raw = rows.get(s) or {}
        votes = raw.get("buy_consensus") or {}
        complete = len({a.get("role") for a in base.get(s, {}).get("analyses", []) if a.get("role")}) == 4
        debated = bool(complete and debates.get(s, {}).get("trader"))
        blockers = list(votes.get("blockers") or [])
        if run.get("status") == "failed":
            blockers.insert(0, "technical_failure")
        elif not complete:
            blockers.insert(0, "missing_coverage")
        elif not debated:
            blockers.insert(0, "missing_debate")
        elif not raw:
            blockers.insert(0, "missing_decision")
        elif not votes:
            blockers.insert(0, "legacy_unclassified")
        count = votes.get("votes")
        filled = any((x.get("code") or x.get("symbol")) == s and x.get("action") == "BUY" for x in fills)
        if raw.get("action") == "BUY" and not filled:
            blockers.append("not_filled")
        yield dict(symbol=s, cycle=run["cycle_id"], complete=complete, debated=debated, action=raw.get("action"),
                   votes=count, filled=filled, blockers=list(dict.fromkeys(blockers)),
                   first_blocker=blockers[0] if blockers else None)


def weekly(runs, start, end):
    """Half-open NY date interval. Count the research funnel separately from actual fills."""
    funnel, first, blockers = Counter(), Counter(), Counter()
    details, stock_days = [], set()
    for run in runs:
        if (run.get("market") != "us" or not run.get("scheduled_slot") or run.get("research_study")
                or not run.get("started_at")):
            continue
        day = datetime.fromisoformat(run["started_at"]).astimezone(NY).date()
        if not start <= day < end:
            continue
        funnel["rounds"] += 1
        funnel[run["status"]] += 1
        funnel["retries"] += int(bool(run.get("automatic_retry")))
        funnel["tokens"] += ((run.get("model_usage") or {}).get("totals") or {}).get("total_tokens") or 0
        screening = _phase(run, "screening", {})
        funnel["scored"] += screening.get("scored_count") or 0
        for plan in (screening.get("watch_comparison") or {}).values():
            funnel["watch_" + plan["state"]] += 1
        for row in research_rows(run):
            details.append(row)
            if row["first_blocker"]:
                first[row["first_blocker"]] += 1
            blockers.update(row["blockers"])
            if run["status"] != "completed":
                continue
            stock_days.add((day, row["symbol"]))
            funnel["selected"] += 1
            funnel["coverage"] += row["complete"]
            funnel["debated"] += row["debated"]
            funnel["known_ballots"] += row["votes"] is not None
            funnel["any_buy_vote"] += (row["votes"] or 0) > 0
            funnel["research_buy"] += row["action"] == "BUY"
            funnel["executed_buy"] += row["filled"]
    return dict(start=str(start), end_exclusive=str(end), counts=dict(funnel), stock_days=len(stock_days),
                tokens_per_debate=round(funnel["tokens"]/funnel["debated"]) if funnel["debated"] else None,
                first_blockers=dict(first), all_blockers=dict(blockers), rows=details)


def outcome_summary(db, start, end):
    """One first observation per stock, NY day and stage. Do not count missing horizons as losses."""
    lower, upper = (datetime.combine(day, datetime.min.time(), tzinfo=NY).astimezone(ZoneInfo("UTC")).isoformat()
                    for day in (start, end))
    groups = defaultdict(lambda: Counter(records=0, observed=0, pending=0, missing=0, excess_count=0))
    seen, examples = set(), defaultdict(list)
    for row in db.execute("""
        WITH h(n) AS (VALUES(1),(5),(20))
        SELECT o.at,o.symbol,o.category,o.stage,o.details,h.n,r.price_return,r.excess_return,r.status
        FROM observations o CROSS JOIN h
        LEFT JOIN outcomes r ON r.observation_id=o.id AND r.horizon=h.n
        WHERE o.market='us' AND o.at>=? AND o.at<? AND o.stage IN ('research','screening','paper_fill')
        ORDER BY o.at,o.id,h.n""", (lower, upper)):
        at, symbol, action, stage, raw, horizon, price, excess, status = row
        day = datetime.fromisoformat(at).astimezone(NY).date()
        key = (stage, symbol, day, horizon)
        if key in seen:
            continue
        seen.add(key)
        details = json.loads(raw)
        if stage == "research" and action == "BUY":
            action = {3:"probe", 4:"normal"}.get((details.get("buy_consensus") or {}).get("votes"),"unclassified_buy")
        if stage == "paper_fill" and action == "SELL":
            action = "protective_sell" if str(details.get("receipt") or "").startswith("protect-") else "other_sell"
        group = groups[stage,action,horizon]
        group["records"] += 1
        if price is None:
            group["missing" if status == "missing_price" else "pending"] += 1
            continue
        group["observed"] += 1
        group["price_sum"] += price
        if excess is None:
            continue
        group["excess_count"] += 1
        group["excess_sum"] += excess
        if stage == "research" and horizon == 20 and action in ("WATCH","probe","normal"):
            case = ("missed" if excess > 0 else "avoided") if action == "WATCH" else "underperformed"
            if excess and (case != "underperformed" or excess < 0):
                examples[case].append(dict(symbol=symbol, date=str(day), excess=excess))
    summary = []
    for (stage, action, horizon), stats in sorted(groups.items()):
        total, delta = stats.pop("price_sum",0), stats.pop("excess_sum",0)
        summary.append(dict(stage=stage, group=action, horizon=horizon, **stats,
                            mean_return=total/stats["observed"] if stats["observed"] else None,
                            mean_excess=delta/stats["excess_count"] if stats["excess_count"] else None))
    return {"groups":summary, "examples_20d":{k:sorted(v,key=lambda x:(-abs(x["excess"]),x["symbol"]))[:3]
                                             for k,v in examples.items()}}


def _new_book(cash):
    return dict(cash=cash, holdings=[], highWaterMark=cash, tradeHistory=[], turnover=0., fees=0.,
                max_drawdown=0., unavailable=[], skipped=[], marks=[], equity=cash)


def _apply(book, tick, signals, slippage):
    """A tick is one immutable, complete as-of quote frame shared by both books."""
    stamp, prices = tick["time"], tick["prices"]
    positions = {h["code"]: h for h in book["holdings"]}
    required = set(positions) | {s["symbol"] for s in signals}
    if not all(s in prices and math.isfinite(prices[s]) and prices[s] > 0
               and quote_fresh("us", tick["times"].get(s), stamp) for s in required):
        book["unavailable"].append(tick["id"])
        return
    auto, trading, market = tick["auto"], tick["trading"], tick["market"]
    market = {**market, "trading": {**market.get("trading", {}), "slippage": slippage}}
    result = build_orders(signals, account=book, prices=prices, allowed_symbols=required,
                          market_config=market, autonomous_config=auto, trading_config=trading, now=stamp.astimezone(NY))
    costs = market.get("trading", {})
    for order in result["orders"]:
        s, side, n = order["symbol"], order["side"], order["shares"]
        price = paper_fill_price(prices[s], side, costs)
        gross = price*n
        fee = gross * float(costs.get("commission_rate") or 0)
        if costs.get("stamp_tax_side") in (side.lower(),"both"):
            fee += gross * float(costs.get("stamp_tax") or 0)
        pos = positions.get(s, {"code":s,"shares":0,"costPrice":0,"highPrice":price})
        if side == "BUY":
            if price > order["max_buy_price"] or gross + fee > book["cash"]:
                book["skipped"].append([tick["id"],s,"limit_or_cash"])
                continue
            book["cash"] -= gross + fee
            pos["costPrice"] = (pos["costPrice"]*pos["shares"]+gross+fee)/(pos["shares"]+n)
            pos["shares"] += n
            pos["probe"] = next((x.get("probe", False) for x in signals if x.get("symbol")==s), False)
        else:
            assert n <= pos["shares"]
            pos["shares"] -= n
            if order.get("protection_stage") in ("take_profit_1","take_profit_2"):
                pos["takeProfit1Done" if order["protection_stage"].endswith("1") else "takeProfit2Done"] = True
            book["cash"] += gross-fee
        if pos["shares"]:
            positions[s] = pos
        else:
            positions.pop(s, None)
        book["turnover"] += gross
        book["fees"] += fee
        source = next((x for x in signals if x.get("symbol")==s), {})
        book["tradeHistory"].append(dict(code=s, action=side, shares=n, price=price, fees=fee,
                                          probe=source.get("probe", False),
                                          date=stamp.isoformat(), event=tick["id"]))
    for s, p in positions.items():
        p["highPrice"] = max(p["highPrice"],prices[s])
    book["holdings"] = list(positions.values())
    equity = book["cash"] + sum(p["shares"] * prices[s] for s,p in positions.items())
    book["equity"] = equity
    book["highWaterMark"] = max(equity, book["highWaterMark"])
    book["max_drawdown"] = min(book["max_drawdown"], equity/book["highWaterMark"]-1)
    book["marks"].append(dict(at=stamp.isoformat(), equity=equity, cash=book["cash"]))


def paired_books(ticks, *, cash, slippage_bps=None):
    """Only previously reviewed signals. No carry-over, replay, or re-scaling the probe."""
    if not math.isfinite(cash) or cash <= 0 or (slippage_bps is not None and not 0 <= slippage_bps < 10000):
        raise ValueError("invalid study parameters")
    books, seen = {k:_new_book(cash) for k in ("four_only","three_or_four")}, set()
    for tick in sorted(ticks,key=lambda x:x["time"]):
        stamp = tick["time"]
        if tick["id"] in seen:
            continue
        seen.add(tick["id"])
        if not in_session("us", stamp):
            for book in books.values():
                book["skipped"].append([tick["id"],None,"closed"])
            continue
        for mode, book in books.items():
            signals = []
            held = {h["code"]:h for h in book["holdings"]}
            for row in tick["decisions"]:
                code, action = row["symbol"], row.get("action")
                if action not in ("BUY","SELL"):
                    continue
                consensus = row.get("buy_consensus") or {}
                votes = consensus.get("votes")
                if action == "BUY" and (votes not in (3,4) or consensus.get("blockers") or
                        (votes == 3 and (mode == "four_only" or code in held))):
                    continue
                if action == "BUY" and held.get(code, {}).get("probe"):
                    # Require a fresh four-role study as well as a verified new event.
                    review = row.get("probe_research") or {}
                    if not (votes == 4 and review.get("new_evidence") and review.get("coverage") == 4
                            and review.get("source") and review["source"] != tick["id"]):
                        continue
                if action == "SELL" and code not in held:
                    continue
                if action == "BUY":
                    stop, cap, target = (row.get(k) or 0 for k in ("downside_stop","max_buy_price","upside_target"))
                    if not (0 < stop < cap < target and target-cap >= 1.5*(cap-stop)):
                        book["skipped"].append([tick["id"],code,"plan"])
                        continue
                    if tick["prices"].get(code, math.inf) <= stop:
                        book["skipped"].append([tick["id"],code,"stop"])
                        continue
                signals.append(dict({k:row[k] for k in ("symbol","action","target_weight","confidence","reason","max_buy_price")
                                     if k in row}, probe=action == "BUY" and votes == 3))
            slip = slippage_bps/10000 if slippage_bps is not None else tick["market"].get("trading", {}).get("slippage", 0)
            _apply(book, tick, signals, float(slip or 0))
    valid = not any(b["unavailable"] for b in books.values())
    return dict(books=books, comparable=valid and bool(books["four_only"]["marks"]),
                equity_difference=books["three_or_four"]["equity"]-books["four_only"]["equity"]
                if valid and books["four_only"]["marks"] else None)

def _recent(directory, pattern, start):
    # File names use the server day. Leave time for NY midnight and a late finish.
    cutoff = (start - timedelta(days=2)).strftime("%Y%m%d")
    for path in sorted(directory.glob(pattern)):
        if path.name[:8] < cutoff:
            continue
        try:
            yield json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue


def weekly_snapshot(db, root, current):
    """Trailing seven NY calendar days, separately from long-horizon matured cohorts."""
    end = current.astimezone(NY).date() + timedelta(days=1)
    start = end - timedelta(days=7)
    runs = {run["cycle_id"]:run for run in _recent(root/"analysis_runs","????????T????-us-*.json",start)
            if run.get("scheduled_slot") and not run.get("research_study") and run.get("started_at")
            and start <= datetime.fromisoformat(run["started_at"]).astimezone(NY).date() < end}
    report = weekly(runs.values(),start,end)
    report["outcomes"] = outcome_summary(db,start,end)
    report["older_signals"] = outcome_summary(db,start-timedelta(days=35),start)
    report.update(audit_books(root,runs,start,current))
    return report


def audit_books(root, runs, start, current):
    """Use the same immutable receipts for both the rolling and the fixed study windows."""
    report = {}
    ticks, unresolved, missing_quotes = [], set(), []
    for audit in _recent(root/"trading"/"audit","*-us-*.json",start):
        key = audit.get("idempotency_key")
        if key not in runs or not audit.get("comparison"):
            continue
        run = runs[key]
        checkpoint = run.get("checkpoints",{}).get("final_decision",{})
        if (not run.get("decision_fingerprint") or audit.get("decision_fingerprint") != run["decision_fingerprint"]
                or not checkpoint.get("completed_at") or run.get("status") != "completed"):
            continue
        ready = datetime.fromisoformat(checkpoint["completed_at"])
        stamp = datetime.fromisoformat(audit["generated_at"])
        if not ready <= stamp <= current or ready.astimezone(NY).date() != stamp.astimezone(NY).date():
            continue
        comparison = audit["comparison"]
        signals = []
        for row in run.get("decisions") or []:
            if row.get("action") not in ("BUY","SELL"):
                continue
            symbol = row["symbol"]
            if symbol in comparison["blocked"]:
                unresolved.add(key)
                continue
            # A fresh quote can still predate completion of the model decision.
            raw = str(audit.get("quote_times",{}).get(symbol) or "")
            if not quote_fresh("us",raw,stamp):
                missing_quotes.append([key,symbol])
                continue
            q = datetime.strptime(raw,"%Y%m%d%H%M%S") if raw.isdigit() else datetime.fromisoformat(raw)
            if q.tzinfo is None:
                q = q.replace(tzinfo=NY)
            if not ready < q <= stamp:
                missing_quotes.append([key,symbol])
                continue
            signals.append(row)
        ticks.append(dict(comparison, id=key, time=stamp, decisions=signals,
                          prices=audit["prices"],times=audit["quote_times"]))
    covered = {t["id"] for t in ticks}
    unavailable = [k for k,r in runs.items() if r["status"] == "completed" and k not in covered
                   and any(d.get("action") in ("BUY","SELL") for d in r.get("decisions") or [])]
    report["comparison_frames"] = len(covered)
    report["missing_frames"] = unavailable
    report["blocked_cycles"] = sorted(unresolved)
    report["unusable_quotes"] = missing_quotes
    if ticks:
        report["initial_cash"] = 100000
        report["comparison"] = paired_books(ticks,cash=report["initial_cash"])
        if missing_quotes or unavailable or unresolved:
            report["comparison"].update(comparable=False,equity_difference=None)
    return report
