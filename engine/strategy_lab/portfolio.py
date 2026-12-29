"""Deterministic, local-only simulated ledgers. Signals at close, fills at next open."""
from __future__ import annotations

from collections import defaultdict
from math import floor, sqrt
from statistics import fmean, stdev

from engine.trading.prices import paper_fill_price
from .filings import number
from .signals import ARMS, LIFE

INITIAL = 100_000.
MAX_ISSUER = .18
MAX_INDUSTRY = .40
INVESTED = .90


def cap_weights(weights, rows):
    """Scale whole groups together, leave any unallocated budget in cash."""
    result = {s: w for s, w in weights.items() if w > 0}
    for key, limit in (("issuer", MAX_ISSUER), ("industry", MAX_INDUSTRY), (None, INVESTED)):
        totals = defaultdict(float)
        for s, w in result.items():
            totals[rows[s].get(key)] += w
        for s in result:
            result[s] *= min(1., limit / totals[rows[s].get(key)])
    return result


def drawdown(values):
    peak = values[0]
    worst = 0.
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v/peak-1)
    return worst


class Ledger:
    def __init__(self, name, slip=.001):
        if not 0 <= slip < .1:
            raise ValueError("invalid slippage rate")
        self.name = name
        self.config = dict(slippage=slip, price_decimals=2)
        self.cash = INITIAL
        self.qty = {}
        self.flows = defaultdict(float)
        self.basis = {}
        self.last = {}
        self.targets = {}
        self.pending = False
        self.nav = [INITIAL]
        self.closed = []
        self.cost = self.traded = self.exposure = 0.
        self.worst_gap = 0.
        self.stale = 0

    def queue(self, target, rebalance=False):
        self.pending = self.pending or rebalance or target != self.targets
        self.targets = target

    def mark(self, day, bars):
        # Determine tradability using opening quotes only. Today's volume/high/close
        # must never decide whether a simulated open was fillable.
        opens = {}
        for s in self.qty.keys() | self.targets.keys():
            opening = number((bars.get(s) or {}).get("open"))
            if opening and opening > 0:
                opens[s] = opening
        equity = self.cash + sum(n*opens.get(s, self.last[s]) for s, n in self.qty.items())
        gap = equity/self.nav[-1]-1
        self.worst_gap = min(self.worst_gap, gap)
        fills = []
        if self.pending:
            self.pending = any(s not in opens for s in self.qty.keys() | self.targets.keys())
            deltas = {}
            for s, price in opens.items():
                want = floor(equity*self.targets.get(s, 0)/price)
                deltas[s] = want-self.qty.get(s, 0)
            for s in sorted(deltas, key=lambda s: (deltas[s] > 0, s)):
                n = deltas[s]
                if not n:
                    continue
                side = "BUY" if n > 0 else "SELL"
                fill = paper_fill_price(opens[s], side, self.config)
                if fill <= 0:
                    raise ValueError("invalid simulated price")
                if n > 0:
                    n = min(n, floor(self.cash/fill))
                if not n:
                    continue
                old = self.qty.get(s, 0)
                left = old+n
                pnl = 0.
                if n > 0:
                    self.basis[s] = (self.basis.get(s, 0)*old + n*fill)/left
                else:
                    pnl = -n*(fill-self.basis[s])
                if left:
                    self.qty[s] = left
                    self.last[s] = opens[s]
                else:
                    del self.qty[s], self.basis[s]
                    self.closed.append((len(self.nav), s))
                self.cash -= n*fill
                self.flows[s] -= n*fill
                cost = n*(fill-opens[s])
                self.cost += cost
                self.traded += abs(n*fill)
                fills.append(dict(day=day, book=self.name, symbol=s, side=side, shares=abs(n),
                                  open=opens[s], price=fill, slippage=cost, realized=pnl, left=left))
        for s in self.qty:
            price = number((bars.get(s) or {}).get("close"))
            if price and price > 0:
                self.last[s] = price
            else:
                self.stale += 1
        gross = sum(n*self.last[s] for s, n in self.qty.items())
        self.nav.append(self.cash+gross)
        self.exposure += gross/self.nav[-1]
        return fills, dict(day=day, book=self.name, nav=self.nav[-1], cash=self.cash,
                           positions=len(self.qty), exposure=gross/self.nav[-1], gap=gap)

    def metrics(self):
        return dict(book=self.name, net=self.nav[-1]/INITIAL-1, max_drawdown=drawdown(self.nav),
                    worst_gap=self.worst_gap, exposure=self.exposure/max(1, len(self.nav)-1),
                    closed=len(self.closed), open=len(self.qty), slippage=self.cost,
                    turnover=self.traded/INITIAL, stale_marks=self.stale)

    def attribution(self):
        for symbol, flow in sorted(self.flows.items()):
            shares = self.qty.get(symbol, 0)
            pnl = flow + shares*self.last[symbol]
            yield dict(book=self.name, symbol=symbol, shares=shares, pnl=pnl,
                       contribution=pnl/INITIAL)


def competition(books, window=126, minimum=10):
    """Monthly decision. Freeze immature arms at equal budget. Limit tilt to ±25%."""
    weights = dict.fromkeys(ARMS, 1/len(ARMS))
    scores = {}
    for arm in ARMS:
        book = books[arm]
        n = len(book.nav)-1
        if n < window or sum(t > n-window for t, _ in book.closed) < minimum:
            continue
        v = book.nav[-window-1:]
        risk = stdev(b/a-1 for a, b in zip(v, v[1:]))*sqrt(window)
        scores[arm] = (v[-1]/v[0]-1)/(risk + abs(drawdown(v)) + .02)
    if len(scores) > 1:
        center = fmean(scores.values())
        scale = max(1., max(abs(s-center) for s in scores.values()))
        for arm, score in scores.items():
            weights[arm] *= 1+.25*(score-center)/scale
    return weights, scores


def exit_reason(arm, entry, f, i, monthly):
    if i-entry["index"] >= LIFE[arm]:
        return "expired"
    if f["blocked"]:
        return "unavailable"
    if f["event"] == "material_review":
        return "material_review"
    if arm == "B":
        if entry["branch"] == "breakout" and f["close"] < entry["level"]*.97:
            return "failed_breakout"
        if f["close"] < f["ma60"]:
            return "trend_broken"
    if arm.startswith("E") and f.get("sector_rank", 99) > 3:
        return "rotation"
    if arm == "D" and monthly:
        if f.get("peer_ratio", 0) >= 1 or f.get("own_ratio", 0) >= 1:
            return "discount_closed"
        if arm not in f["signals"]:
            return "thesis_lost"
    if arm == "F" and (monthly or f.get("report_today")) and arm not in f["signals"]:
        return "quality_lost"
    return ""


def select(arm, held, rows, i, monthly):
    exits = {}
    for s in list(held):
        reason = exit_reason(arm, held[s], rows[s], i, monthly)
        if reason:
            exits[s] = reason
            del held[s]
    ranked = sorted(((-r["signals"][arm][0], s) for s, r in rows.items() if arm in r["signals"]))
    limit = 8 if arm == "E_equal" else 5
    for _, s in ranked:
        if len(held) >= limit:
            break
        f = rows[s]
        if s in held or s in exits or f["event"] == "material_review":
            continue
        if any(rows[x]["issuer"] == f["issuer"] for x in held):
            continue
        if arm != "E_equal" and sum(rows[x]["industry"] == f["industry"] for x in held) >= 2:
            continue
        held[s] = dict(index=i, branch=f["signals"][arm][1], level=f["prior_high"])
    return cap_weights(dict.fromkeys(held, INVESTED/limit), rows), exits


def portfolios(rows, targets, weights, veto):
    """Combine per-issuer exposures before execution. One net order per ticker."""
    def blend(budget):
        combined = defaultdict(float)
        for arm, w in budget.items():
            for s, weight in targets[arm].items():
                if rows[s]["issuer"] not in veto:
                    combined[s] += w*weight
        return cap_weights(combined, rows)

    equal = blend(dict.fromkeys(ARMS, 1/len(ARMS)))
    inverse = {s: w/max(.005, rows[s]["vol"]) for s, w in equal.items()}
    scale = sum(equal.values()) / sum(inverse.values()) if inverse else 0
    pool = [s for s, f in rows.items() if not f["blocked"]]
    return dict(equal=equal, half={s: w/2 for s, w in equal.items()},
                matched=cap_weights(dict.fromkeys(pool, sum(equal.values())/max(1, len(pool))), rows),
                risk=cap_weights({s: v*scale for s, v in inverse.items()}, rows),
                adaptive=blend(weights),
                universe=cap_weights(dict.fromkeys(pool, INVESTED/max(1, len(pool))), rows))
