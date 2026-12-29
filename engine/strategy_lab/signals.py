"""Independent US equity hypotheses, evaluated at the close of a single session."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date
from math import isfinite, sqrt
from statistics import fmean, median, stdev

from .filings import number

ARMS = ("A", "B", "C", "D", "E", "F")
LIFE = dict(A=5, B=20, C=10, D=60, E=20, F=60, E_equal=20)


def age(day, previous):
    return (date.fromisoformat(day) - date.fromisoformat(previous)).days


def bar_ok(bar):
    if not bar:
        return False
    o, c, h, low, v = (number(bar.get(k)) for k in ("open", "close", "high", "low", "volume"))
    return all((o, c, h, low, v)) and 0 < low <= min(o, c) <= max(o, c) <= h and v > 0


def technical(stock, days, i):
    if stock.get("market") != "US" or stock.get("kind") != "stock":
        return {}, "universe"
    if i < 60:
        return {}, "short_history"
    window = [stock["bars"].get(d) for d in days[i-60:i+1]]
    if not all(map(bar_ok, window)):
        return {}, "incomplete_prices"
    close = [x["close"] for x in window]
    last, opening = close[-1], window[-1]["open"]
    nominal = stock.get("nominal", {})
    dollars = median((number(nominal.get(d)) or b["close"]) * b["volume"]
                     for b, d in zip(window[-20:], days[i-19:i+1]))
    if dollars < 5_000_000 or (number(nominal.get(days[i])) or last) < 3:
        return {}, "liquidity_or_price"
    returns = [b/a-1 for a, b in zip(close, close[1:])]
    return dict(close=last, gap=opening/close[-2]-1, intraday=last/opening-1,
                d1=returns[-1], d20=last/close[-21]-1, d60=last/close[0]-1,
                ma20=fmean(close[-20:]), ma60=fmean(close[-60:]),
                vol=stdev(returns[-20:]), prior_high=max(close[-21:-1]),
                dip=min(close[-6:-1]) <= fmean(close[-21:-1]) * 1.015,
                dollars=dollars), ""


def _positive(q, *keys):
    return all((number(q.get(k)) or 0) > 0 for k in keys)


def fundamentals(stock, days, i):
    """Date-only disclosures enter at the first subsequent session close.

    Compare the same fiscal quarter across years. A seasonally matched annualized
    earnings multiple is a proxy, not trailing P/E. Reject inconsistent share bases.
    """
    day = days[i]
    data = {}
    for q in stock.get("quarters", []):
        if not q.get("source") or not (q["end"] <= q["disclosed"] < day):
            continue
        if q["end"] not in data or q["disclosed"] > data[q["end"]]["disclosed"]:
            data[q["end"]] = q
    if not data:
        return {}
    q = data[max(data)]
    if age(day, q["end"]) > 155 or age(q["disclosed"], q["end"]) > 95:
        return {}
    f = dict(period=q["end"], notice=q["disclosed"], source=q["source"],
             report_today=days[i-1] <= q["disclosed"] < day)
    prev = [p for p in data.values() if p["period"][-2:] == q["period"][-2:]
            and 340 <= age(q["end"], p["end"]) <= 1130]
    year = next((p for p in prev if age(q["end"], p["end"]) <= 390), None)
    if not year or not _positive(year, "revenue", "income") or not _positive(q, "revenue"):
        return f
    if number(q.get("income")) is None:
        return f
    f.update(growth=q["revenue"]/year["revenue"]-1, earnings=q["income"]/year["income"]-1,
             margin=q["income"]/q["revenue"] - year["income"]/year["revenue"])
    if not _positive(q, "income"):
        return f
    if (_positive(q, "assets", "gross") and _positive(year, "assets", "gross")
            and all(number(t.get(k)) is not None for t in (q, year) for k in ("cfo", "leverage"))):
        f.update(gpa=q["gross"]/q["assets"], gpa_change=q["gross"]/q["assets"]-year["gross"]/year["assets"],
                 coverage=(q["cfo"]+year["cfo"])/(q["income"]+year["income"]),
                 leverage_change=q["leverage"]-year["leverage"])
    if not _positive(q, "eps"):
        return f
    prices = stock.get("nominal", {})
    price = number(prices.get(day))
    if not price or price < 0:
        return f
    def same_basis(end):
        j = bisect_right(days, end, 0, i+1)-1
        if j < 0 or age(end, days[j]) > 7:
            return None
        px = number(prices.get(days[j]))
        close = number(stock["bars"].get(days[j], {}).get("close"))
        if not px or not close or close <= 0:
            return None
        # Comparative EPS may already reflect a subsequent split while the
        # historical nominal share price does not. Skip ambiguous observations.
        factor = (px/close)/(price/stock["bars"][day]["close"])
        return px if .70 <= factor <= 1.30 else None

    if not same_basis(q["end"]):
        return f
    f["multiple"] = price / (4*q["eps"])
    historical = []
    for p in prev:
        if not _positive(p, "income", "eps"):
            continue
        ratio = (q["income"]/q["eps"]) / (p["income"]/p["eps"])
        px = same_basis(p["end"])
        if px and px > 0 and .70 <= ratio <= 1.30:
            historical.append(px / (4*p["eps"]))
    if len(historical) >= 2:
        f["own_ratio"] = f["multiple"]/median(historical)
    return f


def event_branch(stock, day, previous, f):
    """Only compare actual and consensus from the same accounting basis and period."""
    events = [x for x in stock.get("events", []) if x.get("source")
              and previous <= x.get("published", "") < day]
    if any(x.get("kind") == "material_adverse" for x in events):
        return "material_review"
    if "d1" not in f:
        return ""
    for e in events:
        if (e.get("kind") == "earnings" and e.get("basis") and e.get("basis") == e.get("estimate_basis")
                and e.get("period") and e.get("period") == e.get("estimate_period")
                and e.get("estimate_source") and "" < e.get("estimated_on", "") < e["published"]
                and number(e.get("estimate")) is not None and number(e.get("actual")) is not None
                and number(e["actual"]) > number(e["estimate"]) and f["d1"] > 0):
            f["event_source"] = e["source"]
            f["estimate_source"] = e["estimate_source"]
            return "confirmed_beat"
    if not f.get("report_today") or "growth" not in f:
        return ""
    if f["growth"] > 0 and f["earnings"] > 0:
        if f["d1"] >= .01:
            return "report_continuation"
        if f["d1"] <= -.03 and f["margin"] >= 0:
            return "possible_overreaction"
    return ""


def rank_signals(f, peers, sector, market):
    """Keep the hypothesis and rejection reason per arm even for an unselected stock."""
    signals = {}
    reasons = {}
    def consider(arm, ok, score, branch, no):
        if ok and isfinite(score):
            signals[arm] = (score, branch)
        else:
            reasons[arm] = no

    if "d1" not in f:
        return {}, dict.fromkeys(ARMS, f["blocked"])
    others = [p for p in peers if p is not f]
    peer_day = fmean(p["d1"] for p in others) if others else None
    scope = ("market" if market["d1"] <= -.01 else "unknown" if peer_day is None
             else "industry" if peer_day <= -.01 else "issuer")
    f["scope"] = scope
    f["driver"] = "gap" if f["gap"] < f["intraday"] else "intraday"
    review = f["event"] == "material_review"
    consider("A", f["d1"] <= -.015 and not review, -f["d1"], scope+"_"+f["driver"],
             "material_review" if review else "no_drawdown")
    strength = .6*(f["d20"]-market["d20"]) + .4*(f["d60"]-market["d60"])
    breakout = f["close"] >= f["prior_high"]
    pullback = f["dip"] and f["d1"] > 0 and f["close"] >= f["ma20"]
    consider("B", min(f["d20"], f["d60"], strength) > 0 and (breakout or pullback),
             strength, "breakout" if breakout else "recovery", "trend_not_confirmed")
    consider("C", bool(f["event"]) and not review, abs(f["d1"]), f["event"],
             "report_no_signal" if f.get("report_today") else "no_verified_event")
    if sector:
        f.update(sector_score=sector["score"], sector_breadth=sector["breadth"],
                 sector_rank=sector["rank"], single_driver=sector["single_driver"])
    leader = sector and sector["rank"] <= 2 and sector["score"] > 0 and sector["breadth"] >= .5
    consider("E", leader and f["d20"] >= sector["d20"], strength + (sector or {}).get("score", 0),
             "industry_leader", "industry_or_rank" if sector else "insufficient_industry")
    if leader:
        signals["E_equal"] = (sector["score"], "industry_basket")

    multiples = [p["multiple"] for p in others if "multiple" in p]
    if len(multiples) >= 2 and "own_ratio" in f and "coverage" in f:
        f["peer_ratio"] = f["multiple"]/median(multiples)
        discount = 1-(f["peer_ratio"]+f["own_ratio"])/2
        consider("D", max(f["peer_ratio"], f["own_ratio"]) < 1 and f["earnings"] >= 0
                 and f["coverage"] >= .8, discount, "discount_recovery", "discount_or_quality")
    else:
        reasons["D"] = "insufficient_valuation"
    quality = [p["gpa"] for p in others if "gpa" in p]
    if len(quality) >= 2 and "gpa" in f:
        score = f["gpa"]-median(quality)+f["margin"]+min(.5, f["growth"])*.2
        consider("F", f["gpa"] >= median(quality) and f["gpa_change"] > 0 and f["margin"] > 0
                 and f["growth"] > 0 and f["coverage"] >= .8 and f["leverage_change"] <= 3,
                 score, "improving_quality", "quality_or_growth")
    else:
        reasons["F"] = "insufficient_quality"
    return signals, reasons


def snapshot(stocks, days, i):
    day = days[i]
    rows, industries = {}, defaultdict(list)
    for symbol, stock in sorted(stocks.items()):
        features, missing = technical(stock, days, i)
        f = rows[symbol] = dict(features, symbol=symbol, issuer=stock.get("issuer") or symbol,
                                industry=stock.get("industry"), blocked=missing)
        if missing:
            continue
        f.update(fundamentals(stock, days, i))
        f["event"] = event_branch(stock, day, days[i-1], f)
        if f["industry"]:
            industries[f["industry"]].append(f)
    valid = [f for f in rows.values() if not f["blocked"]]
    def aggregate(group):
        result = {k: fmean(r[k] for r in group) for k in ("d1", "d20", "d60")}
        result["breadth"] = fmean(r["d20"] > 0 for r in group)
        return result

    market = aggregate(valid) if valid else dict.fromkeys(
        ("d1", "d20", "d60", "breadth", "trend", "typical_vol", "leading_industry"))
    sectors = {}
    for name, group in industries.items():
        if len(group) < 3:
            continue
        sec = sectors[name] = aggregate(group)
        sec["score"] = .6*(sec["d20"]-market["d20"]) + .4*(sec["d60"]-market["d60"])
        sec["single_driver"] = sec["d20"] > 0 and sum(r["d20"] for r in group) <= max(r["d20"] for r in group)
    for rank, name in enumerate(sorted(sectors, key=lambda k: (-sectors[k]["score"], k)), 1):
        sectors[name]["rank"] = rank
    if valid:
        market.update(trend="up" if market["d60"] > 0 else "down",
                      typical_vol=median(r["vol"] for r in valid)*sqrt(252),
                      leading_industry=next((n for n, s in sectors.items() if s["rank"] == 1), ""))
    for f in rows.values():
        f["signals"], f["reasons"] = rank_signals(f, industries[f["industry"]], sectors.get(f["industry"]), market)
    return rows, market
