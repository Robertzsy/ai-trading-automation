"""US server screening: cached lists identify securities, never today's return."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from engine.atomic_write import write_text_atomic
from engine.trading.sessions import close_time, exchange_time, quote_fresh

VERSION = "us-fresh-20261226"
SYMBOL = re.compile(r"[A-Z]{1,6}(?:\.[A-Z])?")
MIN_COVERAGE = .80


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=7) as response:
        return response.read(2_000_000)


def _directory(name):
    raw = _get("https://www.nasdaqtrader.com/dynamic/SymDir/" + name + ".txt").decode("utf-8-sig")
    created = re.search(r"File Creation Time:\s*(\d{8})", raw)
    if not created:
        raise ValueError("incomplete symbol file")
    result = {}
    for row in csv.DictReader(io.StringIO(raw), delimiter="|"):
        code = (row.get("Symbol") or row.get("ACT Symbol") or "").strip()
        title = row.get("Security Name") or ""
        if (row.get("Test Issue") == row.get("ETF") == "N" and SYMBOL.fullmatch(code)
                and not re.search(r"\b(?:warrants?|units?|rights?|preferred|fund|notes?|debentures?)\b", title, re.I)):
            result[code] = title
    if len(result) < 500:
        raise ValueError("short directory")
    return datetime.strptime(created[1], "%m%d%Y").date().isoformat(), result


def directory_pool(old, now, path, limit=500):
    """Keep known common stocks and rotate a bounded discovery slice each session."""
    day = exchange_time("us", now).date()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["day"] != day.isoformat():
            raise ValueError("refresh")
    except (OSError, KeyError, ValueError, TypeError):
        with ThreadPoolExecutor(max_workers=2) as pool:
            parts = list(pool.map(_directory, ["nasdaqlisted", "otherlisted"]))
        saved = {"day": day.isoformat(), "as_of": min(a for a, _ in parts),
                 "symbols": {s: title for _, rows in parts for s, title in rows.items()}}
        if not 0 <= (day - datetime.fromisoformat(saved["as_of"]).date()).days <= 6:
            raise ValueError("stale directory")
        write_text_atomic(path, json.dumps(saved, ensure_ascii=False))
    directory = saved["symbols"]
    known = {r["symbol"]: r for r in old if r.get("symbol") in directory}
    other = sorted(s for s, name in directory.items() if s not in known and re.search(
        r"\b(?:common stock|ordinary shares|common shares|depositary shares)\b", name, re.I))
    size = min(limit, max(0, limit - len(known), limit // 10))
    # Keep the most liquid core by original provider order, rotate the border too.
    step = day.toordinal()
    keys = list(known)
    core = min(len(keys), limit * 4 // 5)
    border = keys[core:]
    if border:
        i = step * 13 % len(border)
        keys = keys[:core] + border[i:] + border[:i]
    if other:
        i = step * size % len(other)
        other = other[i:] + other[:i]
    symbols = keys[:limit-size] + other[:size] + keys[limit-size:]
    return [dict(known.get(s, {}), symbol=s, name=directory[s]) for s in symbols[:limit]], saved["as_of"]


def price_fields(quote, now):
    """Only current regular hours or a closing print from the last exchange session."""
    price, prev = float(quote["price"]), float(quote["prev_close"])
    if quote.get("market", "us") != "us":
        raise ValueError("wrong_market")
    if not all(math.isfinite(n) and n > 0 for n in (price, prev)) or quote.get("currency") != "USD":
        raise ValueError("price_or_currency")
    change = (price / prev - 1) * 100
    reported = float(quote.get("change_pct", change))
    if not math.isfinite(reported) or abs(change - reported) > .10:
        raise ValueError("inconsistent_return")
    local = exchange_time("us", now)
    raw_time = str(quote["time"])
    when = datetime.strptime(raw_time,"%Y%m%d%H%M%S") if raw_time.isdigit() else datetime.fromisoformat(raw_time)
    when = when.astimezone(local.tzinfo) if when.tzinfo else when.replace(tzinfo=local.tzinfo)
    day = local.date()
    for _ in range(8):
        close = close_time("us", day)
        if close and (day < local.date() or local.strftime("%H:%M") >= "09:30"):
            break
        day -= timedelta(days=1)
    if not close or when.date() != day or when > local + timedelta(seconds=30):
        raise ValueError("wrong_session")
    if day == local.date() and local.strftime("%H:%M") < close:
        if not quote_fresh("us", quote["time"], now):
            raise ValueError("stale_price")
    else:
        end = datetime.fromisoformat(f"{day}T{close}").replace(tzinfo=local.tzinfo)
        if not -300 <= (when-end).total_seconds() <= 900:
            raise ValueError("not_closing_print")
    return dict(price=price, prev_close=prev, change_pct=round(change, 5), time=when.isoformat())


def _batch(symbols):
    text = _get("https://qt.gtimg.cn/q=" + ",".join("us"+s for s in symbols)).decode("gbk", "replace")
    rows = {}
    for code, raw in re.findall(r'v_us([A-Z.]+)="([^"]+)"', text):
        f = raw.split("~")
        if len(f) < 46 or code not in symbols or re.sub(r"\.(?:OQ|N|A|O|K|P|Z|BATS)$", "", f[2]) != code:
            continue
        rows[code] = dict(price=f[3], prev_close=f[4], volume=f[6], time=f[30], change_pct=f[32],
                          currency=f[35], amount=f[37], pe=f[39], cap=f[45])
    return rows


def refresh(rows, now, loader=None):
    indexed = {r["symbol"]: r for r in rows if SYMBOL.fullmatch(str(r.get("symbol", "")))}
    codes = list(indexed)
    errors, clean = Counter(), []
    start = time.monotonic()
    def fetch(batch):
        if time.monotonic()-start > 30:
            return {}, "timeout"
        try:
            return (loader or _batch)(batch), None
        except Exception as exc:
            return {}, type(exc).__name__
    with ThreadPoolExecutor(max_workers=3) as pool:
        batches = [codes[i:i+20] for i in range(0, len(codes), 20)]
        for batch, (quotes, error) in zip(batches, pool.map(fetch, batches)):
            for s in batch:
                q = quotes.get(s)
                if not q:
                    errors[error or "missing_quote"] += 1
                    continue
                try:
                    live = price_fields(q, now)
                    amount, volume, cap = float(q["amount"]), float(q["volume"]), float(q["cap"]) * 1e8
                    pe = float(q.get("pe") or 0)
                    if not all(math.isfinite(n) and n > 0 for n in (amount, volume, cap)):
                        raise ValueError("missing_turnover")
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    errors[str(exc) if str(exc).isidentifier() else "invalid_fields"] += 1
                    continue
                ident = {k:indexed[s][k] for k in ("symbol","name","sector","industry","aliases") if k in indexed[s]}
                clean.append(dict(ident, **live, market_cap=cap, pe=pe if math.isfinite(pe) else 0,
                                  volume=volume, amount=amount, currency="USD", source="tencent"))
    coverage = len(clean) / max(1, len(codes))
    return clean, dict(version=VERSION, source="tencent", requested=len(codes), valid=len(clean),
                       coverage=round(coverage, 4), required=MIN_COVERAGE, errors=dict(errors),
                       latest=max((r["time"] for r in clean), default=None),
                       blocked=not codes or coverage < MIN_COVERAGE)


def lanes(rows, limit, daily, cheap, active, exits):
    """Reserve discovery capacity, never override the final quality gate."""
    from engine.screening.daily_signals import signals_for
    buckets = {k: [] for k in ("recheck", "event", "trend", "pullback")}
    for r in rows:
        item = dict(r, **signals_for(r, daily, "us"))
        key = ("recheck" if r["symbol"] in active or r["symbol"] in exits else
               "event" if any(e.get("association") == "company" for e in item.get("daily_events", []))
               else "pullback" if r["change_pct"] < 0 else "trend")
        item["discovery_group"] = key
        buckets[key].append(item)
    out = {}
    for key, quota in zip(buckets, (10, 10, 20, 20)):
        for r in sorted(buckets[key], key=lambda x: (-cheap(x), x["symbol"]))[:quota]:
            if len(out) < limit:
                out[r["symbol"]] = r
    for r in sorted((r for group in buckets.values() for r in group), key=lambda x: (-cheap(x), x["symbol"])):
        if len(out) < limit:
            out.setdefault(r["symbol"], r)
    return list(out.values())
