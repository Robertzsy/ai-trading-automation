"""Streaming audit trail. Forward returns are computed only after the replay."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import csv
from datetime import date
import json
from pathlib import Path

from engine.trading.prices import paper_fill_price
from .filings import number, purchases
from .portfolio import Ledger, competition, portfolios, select
from .signals import ARMS, LIFE, snapshot

COMBINED = ("equal", "half", "risk", "adaptive", "universe", "matched")


def records(stocks, days, start, slip=.001):
    """Yield each decision without loading any subsequent quote into a book."""
    if not stocks or not days or days != sorted(set(days)):
        raise ValueError("expected US stocks and a sorted, unique exchange calendar")
    for d in days:
        date.fromisoformat(d)
    first = next((i for i, d in enumerate(days) if d >= start), len(days))
    if first < 60 or first >= len(days)-1:
        raise ValueError("need 60 warmup sessions plus two study sessions")
    books = {name: Ledger(name, slip) for name in (*LIFE, *COMBINED)}
    held = {arm: {} for arm in LIFE}
    for i in range(first, len(days)):
        day = days[i]
        bars = {s: stock["bars"].get(day) for s, stock in stocks.items()}
        for book in books.values():
            fills, nav = book.mark(day, bars)
            for fill in fills:
                yield "fills", fill
            yield "nav", nav
        rows, market = snapshot(stocks, days, i)
        valid = [r for r in rows.values() if not r["blocked"]]
        market.update(eligible=len(valid), reports=sum(bool(r.get("notice")) for r in valid),
                      events=sum(bool(r.get("report_today")) for r in valid),
                      valuation=sum(r["reasons"].get("D") != "insufficient_valuation" for r in valid),
                      quality=sum(r["reasons"].get("F") != "insufficient_quality" for r in valid))
        monthly = i == first or day[:7] != days[i-1][:7]
        if monthly:
            weights, scores = competition(books)
            for arm in ARMS:
                yield "budgets", dict(day=day, arm=arm, weight=weights[arm],
                                      score=scores.get(arm), ready=arm in scores)
        yield "regime", dict(day=day, **market)
        targets, exits, veto = {}, {}, set()
        for a in LIFE:
            targets[a], exits[a] = select(a, held[a], rows, i, monthly)
            if a in ARMS:
                veto.update(rows[s]["issuer"] for s, reason in exits[a].items()
                            if reason not in ("expired", "rotation"))
        veto.update(r["issuer"] for r in rows.values() if r.get("event") == "material_review")
        targets.update(portfolios(rows, targets, weights, veto))
        for name, target in targets.items():
            books[name].queue(target, monthly)
        packets = {}
        for s, f in rows.items():
            hit = [a for a in ARMS if a in f["signals"]]
            add = [a for a in ARMS if s in held[a] and held[a][s]["index"] == i]
            drop = [a for a in ARMS if s in exits[a]]
            if hit or drop or f.get("event") == "material_review":
                issuer = f["issuer"]
                packet = packets.setdefault(issuer, dict(day=day, issuer=issuer, symbols=[],
                    matched=[], new=[], exited=[], evidence=[], review=[], veto=issuer in veto))
                packet["symbols"].append(s)
                packet["matched"].extend(hit)
                packet["new"].extend(add)
                packet["exited"].extend(drop)
                if f.get("event") or ("A" in add and f["scope"] in ("unknown", "issuer")):
                    packet["review"].append(f.get("event") or "unexplained_decline")
                packet["evidence"].append({k: v for k, v in f.items() if k != "reasons"})
            for a in LIFE:
                score, branch = f["signals"].get(a, (None, ""))
                if s in exits[a]:
                    state, reason = "exit", exits[a][s]
                elif s in held[a]:
                    state = "new" if held[a][s]["index"] == i else "hold"
                    reason = held[a][s]["branch"]
                elif score is not None:
                    state = "reserve"
                    reason = "material_review" if f.get("event") == "material_review" else "rank_or_cap"
                else:
                    state, reason = "skipped", f["reasons"].get(a, "outside_basket")
                yield "screen", dict(day=day, symbol=s, arm=a, state=state, reason=reason,
                                     score=score, branch=branch, target=targets[a].get(s, 0),
                                     notice=f.get("notice"), period=f.get("period"),
                                     industry=f["industry"], group_veto=f["issuer"] in veto)
        for packet in packets.values():
            packet["conflict"] = bool(packet["exited"] and packet["new"])
            if packet["conflict"]:
                packet["review"].append("conflicting_horizons")
            yield "research", packet
    for book in books.values():
        for position in book.attribution():
            yield "attribution", dict(position, industry=stocks[position["symbol"]].get("industry"))
        yield "metrics", book.metrics()


def forward(stocks, days, directory, slip):
    """Unconstrained next-open to Nth close labels, kept separate from portfolio P&L."""
    positions = {day: i for i, day in enumerate(days)}
    def result(stock, i, h):
        if i+h >= len(days):
            return None
        buy = number(stock["bars"].get(days[i+1], {}).get("open"))
        sell = number(stock["bars"].get(days[i+h], {}).get("close"))
        if not buy or not sell or min(buy, sell) < .01:
            return None
        config = dict(slippage=slip, price_decimals=2)
        return paper_fill_price(sell, "SELL", config)/paper_fill_price(buy, "BUY", config)-1

    with (directory/"screen.csv").open(encoding="utf-8-sig", newline="") as src:
        for row in csv.DictReader(src):
            s, day = row["symbol"], row["day"]
            if row["reason"] in ("universe", "incomplete_prices", "short_history", "liquidity_or_price"):
                continue
            labels = {f"d{h}": result(stocks[s], positions[day], h) for h in (1, 5, 20, 60, 120)}
            yield dict(day=day, symbol=s, arm=row["arm"], state=row["state"], reason=row["reason"], **labels)


def run(data, output, start, end, slip=.001):
    stocks = data["stocks"]
    days = [d for d in data["sessions"] if d <= end]
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    metrics = {}
    with ExitStack() as stack:
        tables = {}
        def write(name, row):
            if name not in tables:
                fp = stack.enter_context((output/(name+".csv")).open("w", encoding="utf-8-sig", newline=""))
                tables[name] = csv.DictWriter(fp, fieldnames=list(row))
                tables[name].writeheader()
            tables[name].writerow(row)
            counts[name] += 1

        file = stack.enter_context((output/"research.jsonl").open("w", encoding="utf-8"))
        review = stack.enter_context((output/"review-queue.jsonl").open("w", encoding="utf-8"))
        for name, row in records(stocks, days, start, slip):
            if name == "research":
                counts["packets"] += 1
                counts["hypotheses"] += len(row["matched"])
                counts["shared"] += int(len(set(row["matched"])) > 1)
                counts["reviews"] += bool(row["review"])
                counts["conflicts"] += row["conflict"]
                packet = json.dumps(row, ensure_ascii=False, allow_nan=False)+"\n"
                file.write(packet)
                if row["review"]:
                    review.write(packet)
            else:
                if name == "metrics":
                    metrics[row["book"]] = row
                write(name, row)
        for s, stock in stocks.items():
            for q in stock.get("quarters", []):
                if q["disclosed"] <= days[-1]:
                    write("repurchases", dict(symbol=s, start=q["start"], end=q["end"], period=q["period"],
                        disclosed=q["disclosed"], repurchase_cash_usd=q.get("repurchase_cash_usd"), source=q["source"]))
            for r in purchases(stock.get("insiders", [])):
                if r["disclosed"] <= days[-1]:
                    write("insiders", {k: r.get(k) for k in ("symbol", "accession", "line", "owners", "role",
                        "transaction", "accepted", "security", "shares", "price", "estimated_usd", "source", "index")})
    with ExitStack() as stack:
        for row in forward(stocks, days, output, slip):
            write("forward", row)
    summary = dict(start=next(d for d in days if d >= start), end=days[-1], one_way_slippage=slip,
                   counts=dict(counts), metrics=metrics)
    (output/"summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    return summary
