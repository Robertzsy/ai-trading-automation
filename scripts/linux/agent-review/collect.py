"""Collect current US book and validated regular-session quotes for a read-only review."""
import json
import math
import os
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

import yaml

from engine.investment.mandate import STRATEGIES
from engine.paths import data_root, runtime_dir
from engine.screening import us_quotes
from engine.trading.sessions import in_session


def credential(key):
    value = os.environ.get(key, "").strip()
    if not value and os.getenv("CREDENTIALS_DIRECTORY"):
        for name in (key, "ata_" + key):
            path = Path(os.environ["CREDENTIALS_DIRECTORY"]) / name
            if path.is_file():
                value = path.read_text().strip()
                break
    if not value:
        raise RuntimeError("Missing service credential " + key)
    return value


def read_api(path):
    token = credential("ATA_ACCESS_TOKEN")
    port = int(os.getenv("INVESTMENT_API_PORT", "8790"))
    request = Request(f"http://127.0.0.1:{port}/api/" + path, headers={"X-ATA-Token": token})
    with build_opener(ProxyHandler({})).open(request, timeout=20) as response:
        data = json.load(response)
    if not data["ok"]:
        raise RuntimeError(path)
    return data


def book_identity(book):
    return book["cash"], {p["code"]: (p["shares"], p["costPrice"]) for p in book["holdings"]}


def collect(out, *, scheduled=False):
    cfg = yaml.safe_load((data_root() / "config/config.yaml").read_text())
    if cfg["trading"]["mode"] != "paper" or "us" not in cfg["markets"]["enable"]:
        raise RuntimeError("Requires a US paper account")
    market = yaml.safe_load((data_root() / "config/market/us.yaml").read_text())
    start = datetime.now(ZoneInfo("America/New_York"))
    screener = runtime_dir() / "screener"
    # Reuse only identifiers from discovery. Even off hours every quote is fetched afresh.
    discovery = screener / "discovery-us.json"
    seed = json.loads(discovery.read_text())["data"] if discovery.is_file() else []
    source = screener / "us-directory.json"
    try:
        pool, asof = us_quotes.directory_pool(seed, start, source if scheduled else out / "directory.json")
    except (OSError, ValueError, KeyError, TimeoutError):
        directory = json.loads(source.read_text())
        asof = directory["as_of"]
        if not 0 <= (start.date() - datetime.fromisoformat(asof).date()).days <= 6:
            raise RuntimeError("No recent security directory")
        pool = [r for r in seed if r["symbol"] in directory["symbols"]][:500]
    if not pool:
        raise RuntimeError("No eligible securities")
    book = read_api("portfolio/us")
    positions = {p["code"]: {"shares": p["shares"], "cost": p["costPrice"]} for p in book["holdings"]}
    listed = {r["symbol"] for r in pool}
    known = {item["symbol"]: item for item in seed}
    pool += [known.get(s, {"symbol": s}) for s in positions if s not in listed]
    quotes, audit = us_quotes.refresh(pool, start)
    prices = {r["symbol"]: r["price"] for r in quotes}
    if audit["blocked"] or not positions.keys() <= prices.keys():
        raise RuntimeError(f"Incomplete book prices or market coverage: {audit}")
    end = datetime.now(start.tzinfo)
    current = read_api("portfolio/us")
    if (in_session("us", start) != in_session("us", end)
            or book_identity(current) != book_identity(book)):
        raise RuntimeError("Session or positions changed during collection")
    equity = book["cash"] + sum(v["shares"] * prices[s] for s, v in positions.items())
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("Invalid equity")
    for symbol, item in positions.items():
        item["price"] = prices[symbol]
        item["weight_pct"] = round(100 * prices[symbol] * item["shares"] / equity, 3)
    mandate = read_api("mandate")["mandate"]
    if not scheduled and (mandate["profile"] != "aggressive" or mandate["selected_by"] == "system-default"):
        raise RuntimeError("Aggressive mandate must already be selected by user")
    limits = {}
    for key, definition in STRATEGIES.items():
        spec = asdict(definition)
        limits[key] = {k: spec[k] for k in (
            "max_total_position_pct", "min_cash_reserve_pct", "max_order_value_pct",
            "max_cycle_turnover_pct", "max_orders_per_cycle", "max_daily_trades")}
        limits[key]["max_position_pct"] = min(market["risk"]["single_stock_max_pct"], spec["max_position_pct"])
    if scheduled:
        from engine.config import cfg as config
        from engine.investment.mandate import round_policy
        active = round_policy("us", config, mandate)["limits"]
        limits[mandate["profile"]] = dict(active, max_position_pct=min(
            active["max_position_pct"], active["single_stock_max_pct"]),
            max_position_count=market["risk"].get("max_position_count"))
    snapshot = dict(as_of=end.isoformat(timespec="seconds"), in_session=in_session("us", end),
                    directory_as_of=asof, profile=mandate["profile"], version=mandate["version"],
                    limits=limits, cash=book["cash"], equity=round(equity, 2), holdings=positions,
                    commission_rate=market["trading"]["commission_rate"], slippage=market["trading"]["slippage"],
                    single_sector_max_pct=market["risk"]["single_sector_max_pct"],
                    quote_audit=audit, quotes=sorted(quotes, key=lambda r: r["symbol"]))
    with (out / "snapshot.json").open("x") as handle:
        json.dump(snapshot, handle, ensure_ascii=False, allow_nan=False)
    print(snapshot["as_of"], snapshot["profile"], audit, list(positions))
    return snapshot


if __name__ == "__main__":
    os.umask(0o077)
    collect(Path(sys.argv[1]).resolve(strict=True))
