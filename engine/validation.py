"""Prospective observations from screening, research decisions and paper fills."""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from engine.atomic_write import write_text_atomic
from engine.paths import runtime_dir
from engine.runtime_lock import ProcessLease

HORIZONS = (1, 5, 20)
BENCHMARKS = {"cn": "510300", "hk": "02800", "us": "SPY", "etf": "510300"}
ACTIONS = {"BUY", "SELL", "HOLD", "WATCH"}
logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS screening_runs (
    id TEXT PRIMARY KEY, market TEXT NOT NULL, at TEXT NOT NULL, audit TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY, stage TEXT NOT NULL, event_id TEXT NOT NULL,
    market TEXT NOT NULL, symbol TEXT NOT NULL, category TEXT NOT NULL,
    at TEXT NOT NULL, scored INTEGER NOT NULL, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    observation_id TEXT NOT NULL REFERENCES observations(id), horizon INTEGER NOT NULL,
    entry_date TEXT NOT NULL, target_date TEXT NOT NULL, status TEXT NOT NULL,
    price_return REAL, benchmark_return REAL, excess_return REAL, hit INTEGER,
    source TEXT, benchmark_source TEXT NOT NULL, checked_at TEXT NOT NULL,
    PRIMARY KEY (observation_id, horizon)
);
CREATE TABLE IF NOT EXISTS quote_attempts (
    market TEXT NOT NULL, symbol TEXT NOT NULL, checked_at TEXT NOT NULL,
    PRIMARY KEY (market, symbol)
);
"""


def record_screening(audit: dict, prefetched: list[dict], scored: list[dict]) -> None:
    """Save the candidate cohort while the engine still has the full input."""
    root = runtime_dir() / "validation" / "screening"
    root.mkdir(parents=True, exist_ok=True)
    event_id = uuid4().hex
    ranking = {row["symbol"]: row for row in audit["candidates"]}
    factors = {row["symbol"]: row for row in scored}
    selected = set(audit["research_symbols"])
    shortlist = set(audit["selected_symbols"])
    pool = {row["symbol"]: row for row in prefetched}
    for symbol in sorted(selected | shortlist):
        pool.setdefault(symbol, {"symbol": symbol})
    cohort = []
    for symbol, info in pool.items():
        rank = ranking.get(symbol, {})
        factor = factors.get(symbol, {})
        quality = factor.get("quality_score")
        qualified = None
        if audit.get("quote_health") and quality is not None:
            # Before diversity/repeat/issuer and capacity exclusions. Absence is not a negative label.
            qualified = quality >= 55 and round(quality + info.get("daily_adjustment", 0), 2) >= 55
        cohort.append({
            "strategy_arms": factor.get("strategy_matches", []),
            "strategy_reasons": factor.get("strategy_reasons", {}),
            "quality_floor_met": qualified, "trigger_id": factor.get("trigger_id"),
            "symbol": symbol, "name": info.get("name"), "scored": symbol in factors,
            "industry": rank.get("industry") or rank.get("sector") or info.get("industry") or info.get("sector"),
            "selected": symbol in selected, "shortlisted": symbol in shortlist,
            "rank": rank.get("rank"), "score": rank.get("selection_score"),
            "factor_score": factors.get(symbol, {}).get("score"),
            "discovery_group": info.get("discovery_group"),
            "quote_time": info.get("time"), "prev_close": info.get("prev_close"),
            "change_pct": info.get("change_pct"), "amount": info.get("amount"),
            "review_signal": factors.get(symbol, {}).get("review_signal"),
            "risk_penalty": factors.get(symbol, {}).get("risk_penalty"),
            "research_score": rank.get("research_score"),
            "excluded_reason": rank.get("excluded_reason"),
            "repeat_penalty": rank.get("repeat_penalty"),
            "same_day_count": rank.get("same_day_count"),
            "recheck_reason": rank.get("recheck_reason"),
            "watch_comparison": audit.get("watch_comparison", {}).get(symbol),
            "rank_comparison": audit.get("rank_comparison", {}).get("candidates", {}).get(symbol),
            "study_selected": (symbol in audit["rank_comparison"]["selected"] if "rank_comparison" in audit else None),
            "data_error": audit["market_data_errors"].get(symbol),
        })
    snapshot = {
        "quote_health": audit.get("quote_health"), "strategy": audit.get("selection_strategy"),
        "id": event_id, "observed_at": datetime.now(timezone.utc).isoformat(), "cohort": cohort,
        **{key: audit[key] for key in ("market", "generated_at", "source", "status", "selection_version",
                                      "discovered_count", "candidate_count", "prefetched_count", "scored_count",
                                      "configured_hard_pool", "rejected", "condition_rejected", "conditions")},
    }
    write_text_atomic(root / f"{event_id}.json", json.dumps(snapshot, ensure_ascii=False, default=str))


def _objects(directory: Path):
    for path in sorted(directory.glob("*.json")):
        value = _read_json(path)
        if value:
            yield value


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("Could not ingest validation source %s", path.name)
        return {}
    return value if isinstance(value, dict) else {}


def _stamp(value, market):
    from engine.desk.data import MARKET_ZONE

    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZoneInfo(MARKET_ZONE[market]))
    return stamp.astimezone(timezone.utc).isoformat()


def _insert(db, stage, event_id, market, symbol, category, at, details, *, scored=False):
    from engine.data.securities import canonical_symbol

    if market not in BENCHMARKS or not event_id:
        return
    symbol = canonical_symbol(symbol, market)
    stamp = _stamp(at, market)
    if symbol and stamp:
        identity = f"{stage}:{event_id}:{market}:{symbol}"
        db.execute("INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (identity, stage, event_id, market, symbol, category, stamp, int(scored),
                    json.dumps(details, ensure_ascii=False, default=str)))


def _decisions(db, stage, event_id, market, at, rows, *, source):
    for item in rows or []:
        if not isinstance(item, Mapping):
            continue
        action = str(item.get("action") or "").upper()
        if action in ACTIONS:
            details = {key: item.get(key) for key in ("confidence", "target_weight", "reason")}
            details["strategy_arms"] = item.get("strategy_arms") or item.get("strategy_entry", {}).get("arms", [])
            if source == "workflow" and isinstance(item.get("buy_consensus"), Mapping):
                details["buy_consensus"] = item["buy_consensus"]
            _insert(db, stage, event_id, market, item.get("symbol"), action, at, {**details, "source": source})


def _fill(db, market, item, *, receipt=None, fallback_at=None, legacy_index=None):
    if not isinstance(item, Mapping):
        return
    action = str(item.get("action") or "").upper()
    if action not in {"BUY", "SELL"} or item.get("status", "filled") != "filled":
        return
    symbol = item.get("code") or item.get("symbol")
    event_id = item.get("id")
    if not event_id:
        if legacy_index is None:
            return
        identity = json.dumps([market, legacy_index, item], sort_keys=True, default=str).encode()
        event_id = hashlib.sha256(identity).hexdigest()
    details = {key: item.get(key) for key in ("price", "shares", "fees", "decision_id", "note")}
    details["strategy_arms"] = item.get("strategy_arms", [])
    _insert(db, "paper_fill", event_id, market, symbol, action, item.get("date") or fallback_at,
            {**details, "receipt": receipt})


def _ingest(db, root: Path):
    for audit in _objects(root / "validation" / "screening"):
        market, event_id, at = audit["market"], audit["id"], audit["observed_at"]
        inserted = db.execute("INSERT OR IGNORE INTO screening_runs VALUES (?, ?, ?, ?)",
                              (event_id, market, at, json.dumps(audit, ensure_ascii=False)))
        if not inserted.rowcount:
            continue
        for item in audit["cohort"]:
            category = "selected" if item["selected"] else "not_selected" if item["scored"] else "not_scored"
            _insert(db, "screening", event_id, market, item["symbol"], category, at, item, scored=item["scored"])

    for run in _objects(root / "analysis_runs"):
        if (run.get("close_trial") and run.get("research_study") and run.get("scheduled_slot")
                and run.get("market") == "us" and run.get("status") == "completed"
                and not run.get("decision_fingerprint") and not run.get("submit")):
            for item in run.get("decisions") or []:
                if item.get("symbol") in run.get("symbols", []):
                    _insert(db, "close_study", run["cycle_id"], "us", item["symbol"], item["action"],
                            run["completed_at"], {"arm":run["research_study"]})
        if not run.get("research_study") and run.get("status") in {"ready_for_execution", "completed"}:
            check = run.get("checkpoints", {}).get("ready_for_execution", {})
            _decisions(db, "research", run.get("cycle_id"), run.get("market"),
                       check.get("completed_at") or run.get("updated_at"), run.get("decisions"), source="workflow")

    from engine.desk.store import DATABASE_NAME

    desk_db = root / "desk" / DATABASE_NAME
    if desk_db.is_file():
        # Read one consistent WAL snapshot without initializing or migrating the product database.
        with closing(sqlite3.connect(desk_db.resolve().as_uri() + "?mode=ro", uri=True)) as desk:
            for cycle_id, payload, result in desk.execute(
                "SELECT c.id, c.payload, t.result FROM cycles c JOIN tasks t ON t.cycle_id = c.id "
                "WHERE c.status = 'completed' AND t.status = 'done' AND t.result IS NOT NULL "
                "AND json_extract(t.spec, '$.name') = 'final_decision'"
            ):
                cycle = json.loads(payload)
                if not cycle.get("historical"):
                    _decisions(db, "research", cycle_id, cycle["market"], cycle.get("finished_at"),
                               json.loads(result).get("decisions"), source="desk")

    for audit in _objects(root / "trading" / "audit"):
        _decisions(db, "submitted", audit.get("idempotency_key"), audit.get("market"),
                   audit.get("generated_at"), audit.get("decisions"), source="decision_execution")
    for receipt in _objects(root / "trading" / "idempotency"):
        if receipt.get("status") == "completed":
            result = receipt.get("result", {})
            for item in result.get("fills", []):
                _fill(db, receipt.get("market"), item, receipt=result.get("idempotency_key"),
                      fallback_at=receipt.get("completed_at"))
    portfolio = _read_json(root / "data" / "portfolio.json")
    for key, receipt in portfolio.get("execution_receipts", {}).items():
        for item in receipt.get("fills", []):
            _fill(db, receipt.get("market"), item, receipt=key, fallback_at=receipt.get("completed_at"))
    for market, account in portfolio.get("accounts", {}).items():
        for index, item in enumerate(account.get("tradeHistory", [])):
            _fill(db, market, item, legacy_index=index)


def _positive(value):
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def _bars(payload):
    if not isinstance(payload, Mapping) or payload.get("adjusted") is not True or not payload.get("source"):
        return {}
    result = {}
    for row in payload.get("data", []):
        try:
            day = date.fromisoformat(row["date"])
        except (KeyError, TypeError, ValueError):
            continue
        if _positive(row.get("close")) is not None:
            result[day] = (_positive(row.get("open")), _positive(row["close"]))
    return result


def _load_history(loader, symbol):
    try:
        return loader(symbol, lookback=240, timeout=22, strict_adjust=True)
    except Exception as error:  # Providers raise when only unadjusted histories are available.
        logger.info("Adjusted history unavailable for %s (%s)", symbol, type(error).__name__)
        return {}


def _price_due(db, current, loader, max_symbols):
    from engine.desk.data import MARKET_ZONE

    zones = {market: ZoneInfo(name) for market, name in MARKET_ZONE.items()}
    today = {market: current.astimezone(zone).date() for market, zone in zones.items()}
    pending = defaultdict(list)
    observed = {(row["observation_id"], row["horizon"]) for row in db.execute(
        "SELECT observation_id, horizon FROM outcomes WHERE status = 'observed'"
    )}
    for row in db.execute("SELECT * FROM observations"):
        market = row["market"]
        day = datetime.fromisoformat(row["at"]).astimezone(zones[market]).date()
        if day + timedelta(days=1) < today[market] and any((row["id"], horizon) not in observed for horizon in HORIZONS):
            pending[market].append((row, day))
    # A single, per-market trading calendar is used for both sides of each comparison.
    work = defaultdict(list)
    calendar_missing = []
    for market, rows in pending.items():
        benchmark = _load_history(loader, BENCHMARKS[market])
        bars = _bars(benchmark)
        if not bars:
            calendar_missing.append(market)
            continue
        sessions = sorted(day for day in bars if day < today[market])
        for row, day in rows:
            if not sessions or sessions[0] > day:
                continue
            following = [session for session in sessions if session > day]
            for horizon in HORIZONS:
                if len(following) >= horizon and (row["id"], horizon) not in observed:
                    entry, target = following[0], following[horizon - 1]
                    opening, close = bars[entry][0], bars[target][1]
                    if opening is not None:
                        work[(market, row["symbol"])].append((row, horizon, entry, target,
                                                              close / opening - 1, benchmark["source"]))

    attempts = {(row[0], row[1]): row[2] for row in db.execute("SELECT * FROM quote_attempts")}
    def priority(key):
        tier = min({"paper_fill": 0, "submitted": 1, "research": 2, "close_study": 2}.get(
            row["stage"], 3 if row["category"] == "selected" else 4 if row["scored"] else 5)
            for row, *_ in work[key])
        return tier, attempts.get(key, ""), key

    # Reserve capacity for controls even when some fills have no bars.
    ordered = sorted(work, key=priority)
    primary = ordered[:max_symbols - max_symbols // 5]
    others = sorted(ordered[len(primary):], key=lambda key: (attempts.get(key, ""), priority(key)))
    due = primary + others[:max_symbols - len(primary)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        histories = list(pool.map(lambda key: _load_history(loader, key[1]), due))
    stamp = current.isoformat()
    with db:
        for key, history in zip(due, histories):
            bars = _bars(history)
            db.execute("INSERT OR REPLACE INTO quote_attempts VALUES (?, ?, ?)", (*key, stamp))
            for row, horizon, entry, target, benchmark_return, benchmark_source in work[key]:
                opening = bars.get(entry, (None, None))[0]
                close = bars.get(target, (None, None))[1]
                available = opening is not None and close is not None
                returned = close / opening - 1 if available else None
                excess = returned - benchmark_return if available else None
                category = row["category"]
                direction = {"BUY": 1, "SELL": -1}.get(category)
                hit = int(excess * direction > 0) if excess is not None and direction else None
                db.execute("INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                           "ON CONFLICT(observation_id, horizon) DO UPDATE SET "
                           "entry_date=excluded.entry_date, target_date=excluded.target_date, status=excluded.status, "
                           "price_return=excluded.price_return, benchmark_return=excluded.benchmark_return, "
                           "excess_return=excluded.excess_return, hit=excluded.hit, source=excluded.source, "
                           "benchmark_source=excluded.benchmark_source, checked_at=excluded.checked_at "
                           "WHERE outcomes.status <> 'observed'",
                           (row["id"], horizon, entry.isoformat(), target.isoformat(),
                            "observed" if available else "missing_price", returned, benchmark_return, excess, hit,
                            history.get("source") if isinstance(history, Mapping) else None, benchmark_source, stamp))
    coverage = {}
    for key, entries in work.items():
        for row, horizon, *_ in entries:
            market = coverage.setdefault(key[0], {})
            group = market.setdefault(f"{row['stage']}:{horizon}", {"due": 0, "deferred": 0, "missing_price": 0, "priced": 0})
            group["due"] += 1
            if key not in due:
                group["deferred"] += 1
            else:
                outcome = db.execute("SELECT status FROM outcomes WHERE observation_id=? AND horizon=?",
                                     (row["id"], horizon)).fetchone()
                group["priced" if outcome and outcome[0] == "observed" else "missing_price"] += 1
    return {"symbols_checked": len(due), "symbols_due": len(work),
            "unavailable_calendars": calendar_missing, "by_market": coverage}


def _summary(db, checked_at, coverage):
    groups = [dict(row) for row in db.execute(
        "WITH horizons(horizon) AS (VALUES (1), (5), (20)) "
        "SELECT o.market, o.stage, o.category, h.horizon, count(*) AS records, count(r.price_return) AS observed, "
        "sum(CASE WHEN r.status = 'missing_price' THEN 1 ELSE 0 END) AS missing_prices, "
        "round(avg(r.price_return), 6) AS mean_price_return, round(avg(r.excess_return), 6) AS mean_excess_return, "
        "round(avg(r.hit), 6) AS benchmark_direction_hit_rate, "
        "round(avg(CASE WHEN r.excess_return IS NOT NULL THEN r.excess_return > 0 END), 6) AS benchmark_outperform_rate "
        "FROM observations o CROSS JOIN horizons h "
        "LEFT JOIN outcomes r ON r.observation_id = o.id AND r.horizon = h.horizon "
        "GROUP BY o.market, o.stage, o.category, h.horizon ORDER BY o.market, o.stage, o.category, h.horizon"
    )]
    for group in groups:
        group["pending"] = group["records"] - group["observed"] - group["missing_prices"]
    comparisons = [dict(row) for row in db.execute(
        "WITH cohorts AS (SELECT o.market, o.event_id, r.horizon, "
        "avg(CASE WHEN o.category = 'selected' THEN r.price_return END) AS picked, "
        "avg(CASE WHEN o.category = 'not_selected' THEN r.price_return END) AS passed_over "
        "FROM observations o JOIN outcomes r ON r.observation_id = o.id "
        "WHERE o.stage = 'screening' AND o.scored = 1 AND r.status = 'observed' "
        "GROUP BY o.market, o.event_id, r.horizon) "
        "SELECT market, horizon, count(*) AS matched_rounds, round(avg(picked), 6) AS selected_return, "
        "round(avg(passed_over), 6) AS not_selected_return, round(avg(picked - passed_over), 6) AS return_gap "
        "FROM cohorts WHERE picked IS NOT NULL AND passed_over IS NOT NULL GROUP BY market, horizon"
    )]
    versions = [dict(row) for row in db.execute(
        "WITH cohorts AS (SELECT o.market, o.event_id, r.horizon, json_extract(s.audit, '$.selection_version') AS version, "
        "avg(CASE WHEN o.category='selected' THEN r.price_return END) AS chosen, "
        "avg(CASE WHEN o.category='not_selected' THEN r.price_return END) AS rest "
        "FROM observations o JOIN screening_runs s ON s.id=o.event_id JOIN outcomes r ON r.observation_id=o.id "
        "WHERE o.stage='screening' AND o.scored=1 AND r.status='observed' GROUP BY o.market, o.event_id, r.horizon) "
        "SELECT market, version, horizon, count(*) AS rounds, round(avg(chosen-rest),6) AS return_gap "
        "FROM cohorts WHERE chosen IS NOT NULL AND rest IS NOT NULL GROUP BY market, version, horizon"
    )]
    # Count research recommendations once, separately from receipts and paper fills.
    by_votes = [dict(row) for row in db.execute(
        "WITH horizons(horizon) AS (VALUES (1), (5), (20)) "
        "SELECT o.market, json_extract(o.details, '$.buy_consensus.profile') AS profile, "
        "json_extract(o.details, '$.buy_consensus.votes') AS votes, h.horizon, "
        "count(*) AS records, count(r.price_return) AS observed, "
        "round(avg(json_extract(o.details, '$.target_weight')), 6) AS mean_target_weight, "
        "round(avg(r.price_return), 6) AS mean_price_return, round(avg(r.excess_return), 6) AS mean_excess_return, "
        "round(avg(r.hit), 6) AS benchmark_direction_hit_rate "
        "FROM observations o CROSS JOIN horizons h "
        "LEFT JOIN outcomes r ON r.observation_id=o.id AND r.horizon=h.horizon "
        "WHERE o.stage='research' AND o.category='BUY' AND json_extract(o.details, '$.buy_consensus.votes') IN (3,4) "
        "GROUP BY o.market, profile, votes, h.horizon ORDER BY o.market, profile, votes, h.horizon"
    )]
    # Multi-signal entries count once within each arm. These cohorts overlap.
    by_strategy = [dict(row) for row in db.execute(
        "WITH horizons(horizon) AS (VALUES (1),(5),(20)) "
        "SELECT o.stage, o.category, a.value AS arm, h.horizon, count(*) AS records, "
        "count(r.price_return) AS observed, round(avg(r.price_return),6) AS mean_price_return, "
        "round(avg(r.excess_return),6) AS mean_excess_return, round(avg(r.hit),6) AS benchmark_direction_hit_rate "
        "FROM observations o JOIN json_each(o.details,'$.strategy_arms') a CROSS JOIN horizons h "
        "LEFT JOIN outcomes r ON r.observation_id=o.id AND r.horizon=h.horizon "
        "WHERE o.market='us' AND a.value IN ('A','B','C','D','E','F') "
        "GROUP BY o.stage,o.category,a.value,h.horizon ORDER BY o.stage,o.category,a.value,h.horizon"
    )]
    return {
        "us_strategy_cohorts": by_strategy,
        "research_buys_by_consensus": by_votes,
        "screening_by_version": versions,
        "checked_at": checked_at.isoformat(), "screening_rounds": db.execute("SELECT count(*) FROM screening_runs").fetchone()[0],
        "ever_selected_symbols": db.execute("SELECT count(*) FROM (SELECT DISTINCT market, symbol FROM observations "
                                            "WHERE stage = 'screening' AND category = 'selected')").fetchone()[0],
        "groups": groups, "matched_screening": comparisons, "price_collection": coverage,
    }


def collect(root: Path, *, now=None, history_loader=None, max_symbols=48) -> dict:
    from engine.data.fetcher import history

    current = now or datetime.now(timezone.utc)
    directory = root / "validation"
    directory.mkdir(parents=True, exist_ok=True)
    with ProcessLease(directory / "collection.lock"):
        with closing(sqlite3.connect(directory / "evaluation.sqlite3", timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            with db:
                _ingest(db, root)
            details = _price_due(db, current, history_loader or history, max_symbols)
            summary = _summary(db, current, details)
            if os.environ.get("ATA_WEEKLY_COMPARISON", "1") == "1":
                try:
                    from engine.research_comparison import compare
                    trial = compare(db,root,current)
                    if trial:
                        write_text_atomic(directory / "close-study.json", json.dumps(trial, ensure_ascii=False, indent=2)+"\n")
                        summary["close_study"] = {k:trial[k] for k in ("as_of","paused","enough_for_first_review")}
                except Exception:
                    logger.exception("Closing study comparison unavailable, keeping ordinary validation results")
                try:
                    from engine.research_evaluation import weekly_snapshot
                    week = weekly_snapshot(db, root, current)
                    write_text_atomic(directory / "research-week.json", json.dumps(week, ensure_ascii=False, indent=2) + "\n")
                    summary["us_research_week"] = {k:week[k] for k in ("start","end_exclusive","counts","stock_days",
                                                                      "tokens_per_debate","first_blockers","comparison_frames")}
                except Exception:
                    logger.exception("Weekly US study unavailable, keeping ordinary validation results")
        write_text_atomic(directory / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(collect(runtime_dir()), ensure_ascii=False))


if __name__ == "__main__":
    main()
