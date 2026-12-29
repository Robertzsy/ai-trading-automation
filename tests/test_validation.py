from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

from engine import validation
from engine.desk.store import DeskStore
from engine.screening import engine as screening_engine


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_screening_preserves_candidates_outside_final_ranking_and_same_second(tmp_path, monkeypatch):
    monkeypatch.setenv("ATA_VALIDATION_TRACKING", "1")
    monkeypatch.setattr(validation, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(screening_engine, "SCREENING_DIR", tmp_path / "screener")
    monkeypatch.setattr(screening_engine.daily_signals, "load_daily", lambda _now: {"events": []})
    monkeypatch.setattr(screening_engine, "get_screening_store", lambda _: None)
    symbols = [str(600000 + offset) for offset in range(24)]
    monkeypatch.setattr(screening_engine, "_factor_rows", lambda rows, *_: [
        {"symbol": row["symbol"], "potential": 90, "score": 90, "price": 10} for row in rows[:-1]
    ])
    options = {
        "held_symbols": [], "configured_symbols": symbols, "fallback_symbols": [],
        "settings": {"snapshot_limit": 24}, "autonomous_config": {},
        "snapshot_loader": lambda symbols, _: ({code: {"realtime": {"price": 10}} for code in symbols}, {}),
        "now": datetime(2026, 12, 2, 9, tzinfo=timezone.utc),
    }
    result = screening_engine.run_screening("cn", **options)
    screening_engine.run_screening("cn", **options)
    files = list((tmp_path / "validation" / "screening").glob("*.json"))
    assert len(files) == 2
    audit = json.loads(files[0].read_text(encoding="utf-8"))
    assert sum(row["scored"] for row in audit["cohort"]) == 23
    assert len(audit["cohort"]) == 24
    assert {row["symbol"] for row in audit["cohort"] if row["selected"]} == set(result.audit["research_symbols"])
    assert sum(row["scored"] and row["rank"] is None for row in audit["cohort"]) == 3
    assert any(row["data_error"] for row in audit["cohort"] if not row["scored"])


def test_buy_consensus_cohorts_exclude_vetoes_and_legacy_decisions(tmp_path):
    rows = [
        {"symbol": "AAA", "action": "BUY", "target_weight": 0.01, "buy_consensus": {"profile": "neutral", "votes": 3}},
        {"symbol": "BBB", "action": "BUY", "target_weight": 0.04, "buy_consensus": {"profile": "neutral", "votes": 4}},
        {"symbol": "CCC", "action": "WATCH", "buy_consensus": {"profile": "neutral", "votes": 3}},
        {"symbol": "DDD", "action": "BUY", "target_weight": 0.05},
    ]
    write_json(tmp_path / "analysis_runs" / "one.json", {
        "status": "completed", "market": "us", "cycle_id": "one",
        "updated_at": "2026-01-02T21:00:00+00:00", "decisions": rows,
    })

    def history(symbol, **options):
        return {"adjusted": True, "source": "test", "data": [
            {"date": "2026-01-02", "open": 100, "close": 100},
            {"date": "2026-01-05", "open": 100, "close": {"AAA": 105, "BBB": 98}.get(symbol, 100)},
        ]}

    summary = validation.collect(tmp_path, now=datetime(2026, 1, 7, 13, tzinfo=timezone.utc), history_loader=history)
    groups = summary["research_buys_by_consensus"]
    assert len(groups) == 6
    assert all(row["profile"] == "neutral" and row["records"] == 1 for row in groups)
    assert [(row["votes"], row["mean_target_weight"], row["mean_excess_return"])
            for row in groups if row["horizon"] == 1] == [(3, 0.01, 0.05), (4, 0.04, -0.02)]
    assert all(row["observed"] == 0 for row in groups if row["horizon"] > 1)


def test_source_stages_and_matched_forward_returns_use_complete_exchange_dates(tmp_path):
    stamp = "2026-01-02T21:00:00+00:00"
    write_json(tmp_path / "validation" / "screening" / "cohort.json", {
        "market": "us", "id": "one-screen", "observed_at": stamp,
        "cohort": [{"symbol": "AAPL", "scored": True, "selected": True},
                   {"symbol": "MSFT", "scored": True, "selected": False},
                   {"symbol": "NVDA", "scored": False, "selected": False}],
    })
    desk = DeskStore(tmp_path / "desk")
    with desk.transaction(write=True) as db:
        for cycle_id, historical in (("desk-real", False), ("desk-replay", True)):
            db.execute("INSERT INTO cycles (id, request_hash, status, payload, rules, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       (cycle_id, cycle_id, "completed", json.dumps({"market": "us", "historical": historical,
                                                                       "finished_at": stamp}), "{}", stamp))
            db.execute("INSERT INTO tasks (cycle_id, id, spec, status, result) VALUES (?, ?, ?, ?, ?)",
                       (cycle_id, "final", '{"name":"final_decision"}', "done", json.dumps({"decisions": [
                           {"symbol": "AAPL", "action": "BUY", "confidence": 0.7},
                           {"symbol": "MSFT", "action": "SELL", "confidence": 0.8},
                       ]})))
    fill = {"id": "only-one-exit", "code": "MSFT", "action": "SELL", "status": "filled",
            "price": 999, "date": stamp, "shares": 10}
    write_json(tmp_path / "data" / "portfolio.json", {
        "accounts": {"us": {"tradeHistory": [fill]}},
        "execution_receipts": {"receipt": {"market": "us", "fills": [fill], "completed_at": stamp}},
    })
    write_json(tmp_path / "trading" / "audit" / "submission.json", {
        "market": "us", "idempotency_key": "sent", "generated_at": stamp,
        "decisions": [{"symbol": "MSFT", "action": "SELL"}],
    })
    sale_halted = True
    calls = Counter()

    def history(symbol, **options):
        calls[symbol] += 1
        assert options["strict_adjust"] is True
        closes = {"SPY": 103, "AAPL": 110, "MSFT": 90, "NVDA": 120}
        return {"adjusted": symbol != "NVDA", "source": "test:adjusted", "data": [
            {"date": "2026-01-02", "open": 100, "close": 101},
            *([] if symbol == "MSFT" and sale_halted else [
                {"date": "2026-01-05", "open": 100, "close": closes[symbol]},
            ]),
            {"date": "2026-01-06", "open": 100, "close": 999},
        ]}

    first = validation.collect(tmp_path, now=datetime(2026, 1, 6, 13, tzinfo=timezone.utc), history_loader=history)
    assert not first["matched_screening"]
    assert first["ever_selected_symbols"] == 1
    assert not any(group["observed"] for group in first["groups"] if group["horizon"] > 1)
    exit_group = next(row for row in first["groups"] if row["stage"] == "paper_fill" and row["horizon"] == 1)
    assert exit_group["records"] == exit_group["missing_prices"] == 1
    assert exit_group["mean_price_return"] is None

    sale_halted = False
    second = validation.collect(tmp_path, now=datetime(2026, 1, 7, 13, tzinfo=timezone.utc), history_loader=history)
    assert second["matched_screening"] == [{"market": "us", "horizon": 1, "matched_rounds": 1,
                                           "selected_return": 0.1, "not_selected_return": -0.1, "return_gap": 0.2}]
    exit_group = next(row for row in second["groups"] if row["stage"] == "paper_fill" and row["horizon"] == 1)
    assert exit_group["records"] == exit_group["observed"] == 1
    assert exit_group["benchmark_direction_hit_rate"] == 1
    assert exit_group["mean_excess_return"] == -0.13
    with closing(sqlite3.connect(tmp_path / "validation" / "evaluation.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM observations WHERE stage='research'").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM observations WHERE stage='submitted'").fetchone()[0] == 1
        assert db.execute("SELECT details FROM observations WHERE stage='paper_fill'").fetchone()[0].count("999") == 1
        assert db.execute("SELECT target_date FROM outcomes WHERE status='observed' GROUP BY target_date").fetchall() == [("2026-01-05",)]
    assert calls["AAPL"] == 1
