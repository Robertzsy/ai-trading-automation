"""Translate a scheduled US paper screen into dated, reproducible entry scenarios."""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta
from statistics import fmean

from engine.paths import runtime_dir
from engine.screening.daily_signals import issuer
from engine.trading.sessions import close_time, exchange_time
from .filings import number
from .signals import ARMS, snapshot

VERSION = "six-us-v1"


def sessions(now):
    local = exchange_time("us", now)
    day = local.date()
    days = []
    for k in range(110):
        d = day - timedelta(days=k)
        close = close_time("us", d)
        if close and (k or local.strftime("%H:%M") >= close):
            days.append(d.isoformat())
            if len(days) == 61:
                break
    return days[::-1]


def _stock(row, snap, days, now, cache):
    symbol = row["symbol"]
    regular = re.fullmatch(r"[A-Z]{1,6}(?:\.[A-Z])?", symbol) and not re.search(
        r"\b(?:ETF|ETN|warrants?|preferred|units?|fund|trust units)\b", row.get("name") or "", re.I)
    stock = dict(market="US", kind="stock" if regular else "excluded", issuer=issuer(symbol),
                 industry=row.get("industry") or None, bars={}, quarters=[], nominal={})
    if not regular:
        return stock
    for bar in snap.get("history") or []:
        day = str(bar.get("date"))[:10]
        if day in days:
            if day in stock["bars"]:
                stock["bars"].clear()
                return stock
            stock["bars"][day] = {k: number(bar.get(k)) for k in ("open","high","low","close","volume")}
    last = days[-1]
    quote = snap.get("realtime") or {}
    stamp = re.sub(r"\D", "", str(quote.get("time")))[:8]
    if not last.replace("-", "") <= stamp <= exchange_time("us", now).strftime("%Y%m%d"):
        stock["bars"].clear()
        return stock
    mark = number(quote.get("price" if stamp == last.replace("-", "") else "prev_close"))
    close = stock["bars"].get(last, {}).get("close")
    if not mark or not close or abs(mark/close-1) > .005:
        stock["bars"].clear()
        return stock
    try:
        extra = json.loads((cache/(symbol+".json")).read_text(encoding="utf-8"))
        age = now - datetime.fromisoformat(extra["fetched"])
        if extra["symbol"] != symbol or not timedelta(0) <= age <= timedelta(days=7):
            return stock
        q = extra["quarters"]
        if not isinstance(q, list) or any(r["symbol"] != symbol or not isinstance(r["period"], str)
                or not r["period"] or any(r.get(k) is not None and not isinstance(r[k], (float, int))
                for k in ("revenue","income","assets","gross","cfo","leverage","eps")) or
                date.fromisoformat(r["end"]) > date.fromisoformat(r["disclosed"]) for r in q):
            return stock
        nominal = {k: v for k, v in extra["nominal"].items() if k <= last and number(v) and v > 0}
        for key, value in snap.get("adjusted_closes", {}).items():
            if key < days[0] and key in nominal and number(value) and value > 0:
                stock["bars"][key] = {"close": value}
        nominal[last] = mark
        stock.update(quarters=q, nominal=nominal)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return stock


def _plan(f, stock, days, strengths, price):
    """Fixed volatility scenarios, anchored before the current session, never a forecast."""
    signals = []
    for arm in ARMS:
        if arm not in f["signals"]:
            continue
        score, branch = f["signals"][arm]
        signals.append(dict(arm=arm, branch=branch, score=round(score, 6),
                            strength=strengths[arm][f["symbol"]]))
    if not signals or f.get("event") == "material_review" or not price or price <= 0:
        return None
    bars = [stock["bars"][d] for d in days[-21:]]
    volume = bars[-1]["volume"]/fmean(b["volume"] for b in bars[:-1])
    ref = f["close"]
    # Discard an invalidated thesis independently. It must neither veto a
    # different arm nor inflate that arm's size through apparent agreement.
    for signal in signals.copy():
        if signal["branch"] == "breakout" and (volume < 1 or price < f["prior_high"]):
            f["reasons"][signal["arm"]] = "breakout_unconfirmed"
            signals.remove(signal)
        elif signal["arm"] == "A" and price < ref:
            f["reasons"]["A"] = "falling"
            signals.remove(signal)
    if not signals:
        return None
    width = max(.015, min(.06, f["vol"]*1.5))
    stop = round(ref*(1-width), 2)
    target = round(ref*(1+2*width), 2)
    # A stand-alone reversal needs room to recover to a previously observed level.
    if len(signals) == 1 and signals[0]["arm"] == "A":
        target = min(target, round(f["prior_high"], 2))
    from engine.trading.prices import paper_fill_price
    costs = dict(slippage=.001, price_decimals=2)
    fill = paper_fill_price(price, "BUY", costs)
    loss = paper_fill_price(stop, "SELL", costs)
    gain = paper_fill_price(target, "SELL", costs)
    if not stop < price or not loss < fill or gain-fill+1e-8 < 1.5*(fill-loss):
        f["reasons"].update({s["arm"]: "outside_entry_range" for s in signals})
        return None
    return dict(version=VERSION, symbol=f["symbol"], day=days[-1], signals=signals,
                reference=ref, stop=stop, target=target, vol=round(f["vol"], 6),
                volume_ratio=round(volume, 4), industry=f["industry"],
                facts={k: f[k] for k in ("d1", "d20", "d60", "prior_high", "sector_rank",
                       "sector_breadth", "notice", "period", "growth", "earnings", "margin",
                       "peer_ratio", "own_ratio", "coverage", "gpa_change", "source") if k in f})


def attach(scored, snapshots, now, cache=None):
    """Reuse the offline hypotheses on the complete eligible sample before shortlisting."""
    days = sessions(now)
    audit = dict(version=VERSION, day=days[-1] if days else None, valid=0, matched={}, symbols=[])
    if len(days) < 61:
        return audit
    cache = cache or runtime_dir()/"strategy-us"
    stocks = {r["symbol"]: _stock(r, snapshots[r["symbol"]], days, now, cache) for r in scored}
    older = {k for stock in stocks.values() for k in stock["bars"] if k < days[0]}
    dates = sorted(older) + days
    rows, _ = snapshot(stocks, dates, len(dates)-1)
    strengths = {}
    for arm in ARMS:
        scores = {s: f["signals"][arm][0] for s, f in rows.items() if arm in f["signals"]}
        strengths[arm] = {s: round((sum(x < v for x in scores.values()) +
                                   .5*sum(x == v for x in scores.values()))/len(scores), 4)
                          for s, v in scores.items()}
    audit.update(valid=sum(not f["blocked"] for f in rows.values()),
                 matched={a: len(v) for a, v in strengths.items()},
                 symbols=list(stocks), reports=sum("notice" in f for f in rows.values()),
                 unavailable=dict(Counter(f["blocked"] for f in rows.values() if f["blocked"])))
    for row in scored:
        symbol = row["symbol"]
        f = rows[symbol]
        row["strategy_reasons"] = f["reasons"]
        row["strategy_matches"] = [a for a in ARMS if a in f["signals"]]
        if not f["blocked"]:
            plan = _plan(f, stocks[symbol], days, strengths, number(row.get("price")))
            if plan:
                row["strategy_entry"] = plan
    audit["eligible"] = sum("strategy_entry" in r for r in scored)
    return audit


def priority(row, selected=()):
    """Cover distinct hypotheses before duplicating a theme. Never change the quality floor."""
    signals = row.get("strategy_entry", {}).get("signals", [])
    covered = {s["arm"] for r in selected for s in r.get("strategy_entry", {}).get("signals", [])}
    return (any(s["arm"] not in covered for s in signals),
            max((6*s["strength"] for s in signals), default=0) + min(6, 3*max(0, len(signals)-1)))


def check_buy(run, item, now, price, trading, holdings):
    """Rebind to the saved screen and re-price using the broker's actual fill settings."""
    from engine.trading.prices import paper_fill_price
    symbol = item["symbol"]
    audit = run["checkpoints"]["screening"]["result"]
    rows = [r for r in audit["candidates"] if r["symbol"] == symbol]
    if (not run.get("submit") or run.get("research_study") or run.get("market") != "us"
            or not run.get("scheduled_slot") or run.get("label") == "close"
            or audit["quote_health"]["blocked"] is not False or len(rows) != 1
            or symbol not in run["symbols"] or symbol not in audit["research_symbols"]
            or any(issuer(s) == issuer(symbol) for s in holdings)):
        raise ValueError("ineligible")
    row = rows[0]
    plan = row["strategy_entry"]
    saved = item["strategy_entry"]
    signals = plan["signals"]
    arms = [s["arm"] for s in signals]
    if (audit["strategy_screen"]["version"] != VERSION or plan["version"] != VERSION
            or saved["version"] != VERSION or saved.get("blocker") or not item.get("evidence_ids")
            or saved["signals"] != signals or saved["arms"] != arms or not arms
            or not set(arms).issubset(ARMS) or plan["symbol"] != symbol
            or not row["research_selected"] or row.get("excluded_reason")
            or not (row["research_score"] >= 55 and row["quant_score"] >= 55)
            or not (sessions(now)[-1] == plan["day"] == saved["day"] == audit["strategy_screen"]["day"])):
        raise ValueError("signal mismatch")
    stop, target = plan["stop"], plan["target"]
    fill = paper_fill_price(price, "BUY", trading)
    loss = paper_fill_price(stop, "SELL", trading)
    gain = paper_fill_price(target, "SELL", trading)
    if (item["downside_stop"] != stop or item["upside_target"] != target or not stop < price < target
            or not 0 < loss < fill <= item["max_buy_price"] or gain-fill+1e-8 < 1.5*(fill-loss)
            or (arms == ["A"] and price < plan["reference"])
            or (any(s["branch"] == "breakout" for s in signals)
                and (plan["volume_ratio"] < 1 or price < plan["facts"]["prior_high"]))):
        raise ValueError("entry invalid")
    return arms
