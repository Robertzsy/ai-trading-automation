"""Canonical data snapshot: formats, freshness rules, versioning and evidence seeds."""
from __future__ import annotations

import datetime as dt

import pytest

from engine.desk import data as data_mod
from engine.desk import gates


def _bars(count=61, end="2026-11-27", close=352.0):
    end_date = dt.date.fromisoformat(end)
    rows = []
    for index in range(count):
        day = end_date - dt.timedelta(days=count - 1 - index)
        rows.append({"date": day.isoformat(), "open": close - 1, "high": close + 2,
                     "low": close - 2, "close": close, "volume": 1_000_000})
    return {"data": rows, "source": "node:tencent"}


def _fundamentals(period="2026-09-30", fetched="2026-11-28T00:00:00+00:00", status="ok"):
    return {
        "status": status, "provider": "akshare:em", "fetched_at": fetched,
        "latest_report_date": period,
        "records": [{"period_end": period, "period_start": "2026-01-01", "period_type": "cumulative",
                     "disclosed_at": None, "currency": "CNY",
                     "metrics": {"revenue": {"value": 401243.0, "unit": "CNY_million"},
                                 "net_income_parent": {"value": 114115.0, "unit": "CNY_million"},
                                 "eps_basic": {"value": 14.2, "unit": "CNY/share"}}}],
        "gaps": ["upstream did not provide a disclosure date"],
    }


class FakeSources:
    def __init__(self, *, price=352.0, last_trade="2026-11-27", bar_count=61,
                 fundamentals_status="ok", fetched="2026-11-28T00:00:00+00:00"):
        self.price = price
        self.last_trade = last_trade
        self.bar_count = bar_count
        self.fundamentals_status = fundamentals_status
        self.fetched = fetched

    def quote(self, symbol):
        return {"realtime": {"price": self.price, "prev_close": 341.0, "open": 340.0,
                             "high": 353.4, "low": 339.6, "volume": 35_593_034,
                             "time": self.last_trade + " 16:09:04", "change_pct": 3.23},
                "indicators": {"mas": {"ma5": 343.2, "ma20": 381.0}, "ma_alignment": "空头排列",
                               "macd": {"dif": -17.99, "dea": -14.49, "bar": -7.0},
                               "rsi": {"rsi6": 57.03, "rsi14": 17.83},
                               "volume": {"latest": 35_593_034, "ma20": 28_000_000, "ratio": 1.3},
                               "boll": {"upper": 441.91, "mid": 381.0, "lower": 320.09, "width": 31.0}},
                "data_gaps": ["pe"]}

    def bars(self, symbol, lookback=60):
        return _bars(self.bar_count, end=self.last_trade)

    def fundamentals(self, market, symbol, *, force_refresh=True):
        payload = _fundamentals(status=self.fundamentals_status)
        payload["fetched_at"] = self.fetched
        return payload


def _snapshot(**kwargs):
    return data_mod.build_snapshot("hk", ["00700"], "2026-11-28", sources=FakeSources(**kwargs))


def test_quote_and_fundamentals_are_normalised():
    packet = data_mod.canonical_quote({"realtime": {"price": 352.0, "time": "2026/11/27 16:09:04"},
                                       "data_sources": ["node:tencent"], "data_gaps": []},
                                      symbol="00700", market="hk", bars=[])
    assert packet["price"] == 352
    assert packet["currency"] == "HKD"
    assert packet["last_trade_date"] == "2026-11-27"
    assert packet["source"] == "node:tencent"

    fundamentals = data_mod.canonical_fundamentals(_fundamentals(), symbol="00700", market="hk")
    assert fundamentals["status"] == "ok"
    assert fundamentals["latest_report_date"] == "2026-09-30"
    assert fundamentals["records"][0]["period_end"] == "2026-09-30"
    assert fundamentals["records"][0]["metrics"]["revenue"]["unit"] == "CNY_million"


def test_desk_quote_preserves_compact_and_separate_date_encodings():
    for payload in ({"time": "20261127160904"}, {"date": "2026-11-27", "time": "16:09:04"}):
        quote = data_mod.canonical_quote({"realtime": {"price": 352.0, **payload}},
                                         symbol="00700", market="hk")
        assert quote["last_trade_date"] == "2026-11-27"
        assert quote["observed_at"] == "2026-11-27T16:09:04+08:00"
    assert data_mod.symbol_code("USB", "us") == "USB"
    assert data_mod.symbol_code("700.HK", "hk") == "00700"


def test_data_version_is_stable_and_changes_with_content():
    first = _snapshot()
    second = _snapshot()
    assert first["data_version"] == second["data_version"]
    later_fetch = _snapshot(fetched="2026-11-28T09:00:00+00:00")
    assert later_fetch["data_version"] == first["data_version"]
    assert _snapshot(price=360.0)["data_version"] != first["data_version"]


def test_quality_blocks_stale_quote_and_short_history():
    stale = _snapshot(last_trade="2026-10-09")
    codes = {row["code"] for row in stale["quality"]}
    assert "quote_stale" in codes
    assert not data_mod.health(stale)["ok"]

    short = _snapshot(bar_count=20)
    short_codes = {row["code"] for row in short["quality"]}
    assert "bars_short" in short_codes
    assert not data_mod.health(short)["ok"]


def test_quality_warns_on_missing_fundamentals_and_keeps_going():
    snapshot = _snapshot(fundamentals_status="unavailable")
    codes = {row["code"] for row in snapshot["quality"]}
    assert "fundamentals_missing" in codes
    assert data_mod.health(snapshot)["ok"]  # warn only
    assert "财务不可用" in data_mod.health_text(snapshot)


def test_historical_snapshot_filters_bars_and_financial_disclosures(monkeypatch):
    class LaterSources(FakeSources):
        def quote(self, symbol):
            pytest.fail("the current quote is not needed for historical research")

        def fundamentals(self, *args, **kwargs):
            payload = _fundamentals()
            base = payload["records"][0]
            payload["records"] = [dict(base, disclosed_at="2026-11-27"), base,
                                  dict(base, period_end="2026-06-30", disclosed_at="2026-08-20")]
            return payload

    monkeypatch.setattr(data_mod, "canonical_portfolio", lambda *_: pytest.fail("current holdings are not historical"))
    snapshot = data_mod.build_snapshot("hk", ["00700"], "2026-11-26", sources=LaterSources(),
                                       historical=True, cutoff_at="2026-11-26T23:59:59")
    packet = snapshot["symbols"]["00700"]
    assert packet["quote"]["last_trade_date"] == "2026-11-26"
    assert packet["bars"]["rows"][-1]["date"] == "2026-11-26"
    assert [item["disclosed_at"] for item in packet["fundamentals"]["records"]] == ["2026-08-20"]
    assert snapshot["portfolio"]["weights"] is None


def test_health_text_reports_version_and_dates():
    text = data_mod.health_text(_snapshot())
    assert "数据版本" in text
    assert "2026-11-27" in text
    assert "2026-09-30" in text


def test_report_snapshot_facts_separate_quote_close_and_financial_coverage():
    snapshot = _snapshot(price=357.2)
    data = snapshot["symbols"]["00700"]
    records = data["fundamentals"]["records"]
    records.append({**records[0], "disclosed_at": "2026-10-25"})
    facts, = data_mod.report_snapshot_facts(snapshot, ["00700"])
    assert facts["quote"]["price"] == 357.2
    assert facts["quote"]["observed_at"] == "2026-11-27T16:09:04+08:00"
    assert facts["latest_daily_close"] == {"price": 352.0, "trade_date": "2026-11-27"}
    assert facts["financial_disclosure"] == {"total": 2, "with_date": 1}


def test_seed_evidence_covers_quote_bars_and_financials():
    rows = data_mod.seed_evidence(_snapshot())
    ids = {row["id"] for row in rows}
    categories = {row["category"] for row in rows}
    assert any(identifier.endswith("QUOTE") for identifier in ids)
    assert any(identifier.endswith("MA") for identifier in ids)
    assert any(identifier.endswith("FIN-0") for identifier in ids)
    volume = next(row for row in rows if row["id"].endswith("-VOLUME"))
    assert "ma20 28000000" in volume["claim"] and "ratio" not in volume["claim"]
    assert "eps_basic 14.2 CNY/share" in next(row["claim"] for row in rows if row["id"].endswith("FIN-0"))
    assert {"price_action", "financials", "risk"} <= categories
    assert all(row.get("as_of") for row in rows)


def test_data_gate_requires_matching_version():
    rules = __import__("engine.desk.rules", fromlist=["load_rules"]).load_rules()
    cycle = {"data_version": "abc123", "data_blocking": []}
    artifact = {"symbol": "00700", "summary": "结论", "data_version": "other"}
    results = gates.run(["data"], rules, artifact=artifact, artifact_name="research_note",
                        role_rule=rules.roles["technical_analyst"], cycle=cycle,
                        registry=__import__("engine.desk.artifacts", fromlist=["EvidenceRegistry"]).EvidenceRegistry())
    failures = [row.id for row in results if not row.passed]
    assert "data_version_present" in failures

    artifact["data_version"] = "abc123"
    results = gates.run(["data"], rules, artifact=artifact, artifact_name="research_note",
                        role_rule=rules.roles["technical_analyst"], cycle=cycle,
                        registry=__import__("engine.desk.artifacts", fromlist=["EvidenceRegistry"]).EvidenceRegistry())
    assert all(row.passed for row in results)
