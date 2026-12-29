"""Contract tests for the bundled Node stock fetcher."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "stock-fetcher.js"


def _detect(value: str) -> dict | None:
    js = (
        f"const {{detectMarket}} = require({json.dumps(str(SCRIPT))});"
        f"console.log(JSON.stringify(detectMarket({json.dumps(value)})));"
    )
    proc = subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True)
    return json.loads(proc.stdout)


def test_bare_five_digit_code_is_hong_kong():
    assert _detect("00700") == {"market": "hk", "code": "00700"}


def test_existing_market_formats_still_work():
    assert _detect("600519") == {"market": "cn", "code": "sh600519"}
    assert _detect("hk00700") == {"market": "hk", "code": "00700"}
    assert _detect("AAPL") == {"market": "us", "code": "AAPL"}


def test_us_history_recovers_wrong_exchange_and_share_class_suffix():
    js = """
const assert = require('node:assert/strict');
const {getTencentHistory, tencentHistoryCodes} = require(process.argv[1]);
const calls = [];
const loader = async url => {
  const code = new URL(url).searchParams.get('param').split(',')[0]; calls.push(code);
  const count = code.endsWith('.N') ? 60 : 1;
  return JSON.stringify({code:0,data:{[code]:{qfqday:Array.from({length:count},(_,i)=>['2026-01-'+i,1,2,3,1,100])}}});
};
(async () => {
  assert.equal((await getTencentHistory('us','LLY','day',1023,'qfq',loader)).count,60);
  assert.deepEqual(calls,['usLLY.OQ','usLLY.N']);
  assert.equal(tencentHistoryCodes('us','BRK.B')[0],'usBRK.B.OQ');
  assert.deepEqual(tencentHistoryCodes('us','LLY.N'),['usLLY.N']);
  calls.length=0;
  const bad = async url => JSON.stringify({code:0,data:{wrong:{qfqday:Array(60).fill(['x',1,2,3,1,100])}}});
  assert.equal((await getTencentHistory('us','LLY','day',1023,'qfq',bad)).count,0);
})();
"""
    subprocess.run(["node", "-e", js, str(SCRIPT)], check=True, capture_output=True, text=True)


def test_us_history_skips_stale_alias_even_with_a_single_live_bar():
    js = """
const assert = require('node:assert/strict');
const {getTencentHistory} = require(process.argv[1]);
const bars = start => Array.from({length: 40}, (_, i) =>
  [new Date(Date.parse(start) + i * 86400000).toISOString().slice(0, 10), 1, 2, 3, 1, 100]);
(async () => {
  for (const liveBar of [false, true]) {
    const loader = async url => {
      const code = new URL(url).searchParams.get('param').split(',')[0];
      const old = code.endsWith('.OQ');
      const rows = bars(old ? '2013-01-01' : '2026-11-02');
      if (old && liveBar) rows.push(['2026-12-11', 1, 2, 3, 1, 100]);
      return JSON.stringify({code: 0, data: {[code]: {qfqday: rows}}});
    };
    const result = await getTencentHistory('us', 'DELL', 'day', 1023, 'qfq', loader, '2026-12-11');
    assert.equal(result.code, 'usDELL.N');
    assert.equal(result.count, 40);
    assert.equal(result.data[0].date, '2026-11-02');
  }
})();
"""
    subprocess.run(["node", "-e", js, str(SCRIPT)], check=True)


def test_turnover_is_normalized_to_base_units_only_once(monkeypatch):
    from engine.data import external_quotes

    monkeypatch.setattr(external_quotes, "tushare_snapshot", lambda market: {})
    monkeypatch.setattr(external_quotes, "_record_data_quality", lambda *args: None)
    for symbol, market, unit, expected in [
        ("DELL", "us", "base", 123),
        ("600519", "cn", "wan", 1_230_000),
        ("600519", "cn", "base", 123),
    ]:
        quote = {"market": market, "amount": 123, "amount_unit": unit, "pe": 15}
        for _ in range(2):
            external_quotes.enrich_snapshot(symbol, {"realtime": quote})
            assert quote["amount"] == expected
            assert quote["amount_unit"] == "base"


def test_partial_history_cannot_replace_a_52_week_extreme_or_validate_a_conflict():
    from engine.data.external_quotes import _check_annual_range
    quote = dict(time="2026-12-08 12:31:00", price=100, high=102, low=96, high_52w=150, low_52w=70)
    rows = [dict(date="2026-12-07", high=120, low=92)]
    _check_annual_range(quote, rows)
    assert (quote["high_52w"], quote["low_52w"]) == (150, 70)
    quote.update(high_52w=102, low_52w=96)
    _check_annual_range(quote, rows)
    assert "high_52w" not in quote and "low_52w" not in quote
    _check_annual_range(quote, rows * 365)
    assert "high_52w" not in quote


def test_annual_range_is_time_bounded_and_includes_intraday_extremes():
    from datetime import date, timedelta
    from engine.data.external_quotes import _check_annual_range
    end = date(2026, 12, 8)
    quote = dict(time=str(end), price=100, high=130, low=96)
    rows = [dict(date=str(end-timedelta(days=i)), high=120, low=92)
            for i in range(1,364) if (end-timedelta(days=i)).weekday()<5]
    rows.extend([dict(date="2026-12-09", high=150, low=10),dict(date="2025-12-01", high=200, low=20)])
    _check_annual_range(quote, rows)
    assert (quote["high_52w"], quote["low_52w"]) == (130, 92)


def test_history_command_does_not_silently_truncate_to_sixty_rows():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "const recent60 = allData.slice(-60);" not in source
    assert "const requestedLimit = Number.parseInt(option, 10);" in source
    assert "data: historyData" in source


def test_watchlist_is_stored_under_project_runtime():
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'path.join(__dirname, "..", "runtime", "data", "watchlist.json")' in source
    assert "fs.mkdirSync(path.dirname(WATCHLIST_FILE), { recursive: true })" in source


def test_market_list_defaults_to_full_market_and_sina_is_paginated():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "async function getSinaMarketPage" in source
    assert "for (let page = 1; page <= 100; page += 1)" in source
    assert "batch.length === 0 || added === 0" in source
    assert 'scope: boundedLimit > 0 ? "bounded" : "full-market"' in source
    assert "option === undefined ? 0 : Number(option)" in source
    assert '"--retry", "2"' in source
