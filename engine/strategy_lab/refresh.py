"""Bounded side job for point-in-time US filings. No broker or LLM dependency."""
import argparse
import json
import re
import time
from datetime import datetime, timezone, timedelta

from engine.paths import runtime_dir
from engine.strategy_lab.filings import number, quarters
from engine.strategy_lab.signals import bar_ok
from engine.atomic_write import write_text_atomic


def refresh_one(ak, symbol):
    indicators = ak.stock_financial_us_analysis_indicator_em(symbol, "单季报")
    def report(kind, period="单季报"):
        try:
            frame = ak.stock_financial_us_report_em(symbol, kind, period)
            return [r for r in frame[frame.STD_ITEM_CODE.isin(["007002", "003999", "004005999"])].to_dict("records")
                    if isinstance(r.get("REPORT"), str) or kind == "资产负债表"]
        except Exception:
            return []

    # This provider partitions balance-sheet dates between Q1, Q2/Q3 and annual.
    assets = [row for period in ("单季报", "累计季报", "年报") for row in report("资产负债表", period)]
    data = quarters(symbol, [r for r in indicators.to_dict("records") if isinstance(r.get("REPORT_TYPE"), str)],
                    report("现金流量表"), assets)
    if not data:
        raise ValueError("no dated USD reports")
    prices = {}
    try:
        raw = ak.stock_us_daily(symbol=symbol, adjust="")
        for r in raw.tail(1050).to_dict("records"):
            px = number(r.get("close"))
            if px and px > 0:
                prices[str(r["date"])[:10]] = px
    except Exception:
        pass  # valuation unavailable, do not throw away event/quality inputs
    return dict(symbol=symbol, schema=2, fetched=datetime.now(timezone.utc).isoformat(),
                quarters=data[-20:], nominal=prices)


def refresh_prices(ak, symbol, path):
    raw = ak.stock_us_daily(symbol=symbol, adjust="qfq")
    records = []
    for row in raw.tail(1050).to_dict("records"):
        bar = {key: number(row.get(key)) for key in ("open", "high", "low", "close", "volume")}
        if bar_ok(bar):
            records.append(dict(date=str(row["date"])[:10], **bar))
    if len(records) < 61:
        raise ValueError("short history")
    payload = dict(symbol=symbol, source="akshare:sina", adjusted=True, data=records)
    write_text_atomic(path, json.dumps(payload, allow_nan=False, separators=(",", ":")))


def pool(root):
    seen = {}
    for name in ("latest-us", "discovery-us"):
        try:
            data = json.loads((root/"screener"/(name+".json")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for symbol in data.get("strategy_screen", {}).get("symbols", []):
            if re.fullmatch("[A-Z]{1,5}", symbol):
                seen.setdefault(symbol, None)
        for row in data.get("candidates", []) + data.get("data", []):
            symbol = row.get("symbol") or ""
            if re.fullmatch("[A-Z]{1,5}", symbol) and not re.search(
                    r"\b(ETF|ETN|warrants?|preferred|units?)\b", row.get("name") or "", re.I):
                seen.setdefault(symbol, None)
    return list(seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--prices-only", action="store_true")
    args = parser.parse_args()
    import akshare as ak
    root = runtime_dir()
    symbols = pool(root)
    prices = root/"strategy-prices-us"
    prices.mkdir(parents=True, exist_ok=True)
    updated = 0
    for symbol in symbols[:args.limit]:
        try:
            refresh_prices(ak, symbol, prices/(symbol+".json"))
            updated += 1
        except Exception as exc:
            print("daily", symbol, type(exc).__name__, flush=True)
        time.sleep(.5)
    print("prices", updated, flush=True)
    if args.prices_only:
        return
    cache = root/"strategy-us"
    cache.mkdir(parents=True, exist_ok=True)
    done = errors = 0
    for symbol in symbols:
        if done + errors >= args.limit:
            break
        path = cache/(symbol+".json")
        if path.exists() and 0 <= time.time()-path.stat().st_mtime < timedelta(hours=42).total_seconds():
            try:
                if json.loads(path.read_text(encoding="utf-8")).get("schema") == 2:
                    continue
            except (ValueError, OSError):
                pass
        try:
            row = refresh_one(ak, symbol)
            write_text_atomic(path, json.dumps(row, allow_nan=False))
            done += 1
        except Exception as exc:
            errors += 1
            print(symbol, type(exc).__name__, flush=True)
        time.sleep(.75)
    print("updated", done, "failed", errors)
    if errors and not done:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
