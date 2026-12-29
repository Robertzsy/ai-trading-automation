import json
from datetime import datetime, timedelta, timezone

import pytest

from engine.data import fetcher
from engine.strategy_lab import live


NOW = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)


def bars():
    return [dict(date=day, open=99, high=102, low=98, close=100, volume=300000)
            for day in live.sessions(NOW)]


def test_completed_only_and_early_close():
    assert len(live.sessions(NOW)) == 61
    assert live.sessions(NOW)[-1] == "2026-12-28"
    assert live.sessions(NOW.replace(hour=21))[-1] == "2026-12-29"
    holiday = NOW.replace(day=24, hour=18)
    assert live.sessions(holiday - timedelta(minutes=1))[-1] == "2026-12-23"
    assert live.sessions(holiday)[-1] == "2026-12-24"


def test_fallback_preserves_live_quote_and_validates_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("engine.paths.runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(fetcher, "history", lambda *a, **kw: {"error": "offline"})
    cache = tmp_path / "strategy-prices-us"
    cache.mkdir()
    quote = dict(price=101, prev_close=100, time="2026-12-29 10:00:00")
    series = bars()
    future = dict(series[-1], date="2026-12-29", close=999)

    def run(**changes):
        doc = dict(symbol="META", source="akshare:sina", data=series+[future], adjusted=True)
        doc.update(changes)
        (cache / "META.json").write_text(json.dumps(doc))
        return fetcher._us_fallback("META", quote, now=NOW, strategy=True, timeout=5)

    valid = run()
    assert valid["realtime"] == quote
    assert valid["history"] == series
    assert "2026-12-29" not in valid["adjusted_closes"]
    assert run(symbol="MSFT") is None
    assert run(adjusted=False) is None
    assert run(data=series[:-1]) is None
    assert run(data=series[:-1]+[series[-2]]) is None
    quote["prev_close"] = 90
    assert run() is None


@pytest.mark.parametrize("stale", [False, True])
def test_filing_expiry_isolated_from_technical_data(tmp_path, stale):
    days = live.sessions(NOW)
    row = dict(symbol="META")
    series = bars()
    snap = dict(history=series, realtime=dict(price=101, prev_close=100, time="20261229"))
    info = dict(symbol="META", fetched=(NOW-timedelta(days=8 if stale else 1)).isoformat(),
                quarters=[dict(symbol="META", end="2026-09-30", period="Q3",
                               disclosed="2026-11-10")], nominal={})
    (tmp_path / "META.json").write_text(json.dumps(info))
    stock = live._stock(row, snap, days, NOW, tmp_path)
    assert len(stock["bars"]) == 61
    assert bool(stock["quarters"]) == (not stale)
    snap["realtime"]["prev_close"] = 85
    assert not live._stock(row, snap, days, NOW, tmp_path)["bars"]


def test_invalid_breakout_does_not_count_as_agreement():
    days = live.sessions(NOW)
    stock = dict(bars={b["date"]: b for b in bars()})
    facts = dict(symbol="META", industry="", vol=.02, close=100, prior_high=105,
                 signals={"B": (1, "breakout"), "F": (1, "quality")}, reasons={})
    strengths = {a: {"META": .8} for a in facts["signals"]}
    plan = live._plan(facts, stock, days, strengths, 100)
    assert [s["arm"] for s in plan["signals"]] == ["F"]
    assert facts["reasons"]["B"] == "breakout_unconfirmed"
    assert live._plan(facts, stock, days, strengths, 105) is None
