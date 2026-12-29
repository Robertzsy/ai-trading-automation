from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import subprocess
from pathlib import Path

import pytest

from engine import scheduler, validation
from engine.screening import daily_signals
from engine.screening.engine import _quote_issue
from engine.trading import broker, protection
from engine.trading.sessions import in_session, quote_fresh
from engine.trading.risk import _today_trade_count


def bj(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.mark.parametrize("from_date,slot,expected", [
    ("2026-12-13", "21:35", "2026-12-14 22:35"),
    ("2026-12-13", "04:10", "2026-12-15 05:10"),
    ("2026-07-13", "21:35", "2026-07-13 21:35"),
    ("2026-12-13", "01:30", "2026-12-15 01:30"),
    ("2026-12-24 12:00", "04:10", "2026-12-25 02:10"),
    ("2026-12-25", "21:35", "2026-12-28 22:35"),
])
def test_dst_holidays_and_half_days(from_date, slot, expected):
    trigger = scheduler._ExchangeTrigger("us", slot)
    first = trigger.get_next_fire_time(None, bj(from_date))
    assert first == bj(expected)
    assert trigger.get_next_fire_time(first, first) > first


def test_quote_cutoff_and_exchange_trading_date():
    assert not in_session("cn", bj("2026-12-11 15:01"))
    assert not in_session("cn", bj("2026-12-11 12:45"))
    assert not in_session("us", bj("2026-12-11 21:46"))
    now = bj("2026-12-12 01:30")
    assert quote_fresh("us", "2026-12-11 12:29:05", now)
    assert not quote_fresh("us", "2026-12-11 12:24:05", now)
    assert not quote_fresh("us", None, now)
    assert not in_session("us", bj("2026-12-25 02:01"))
    assert _today_trade_count({"tradeHistory":[{"date":"2026-12-11T23:00:00+08:00"}]},
                              now.astimezone(ZoneInfo("America/New_York"))) == 1


def test_stale_alias_and_floor():
    now = bj("2026-12-12 01:30")
    def sample(gap):
        return {"realtime":{"price":100,"time":"2026-12-11 12:29:00"},
                "history":[{"date":str((now - timedelta(days=21-i+(gap if i < 20 else 0))).date()), "close":100}
                           for i in range(21)]}
    assert _quote_issue(sample(1000), "us", now, strict=True) == "discontinuous_history"
    assert not _quote_issue(sample(0), "us", now, strict=True)
    assert _quote_issue(sample(0), "us", now+timedelta(days=8), strict=True) == "stale_quote"
    _, selected = daily_signals.rank_and_select([dict(symbol="X", quality_score=54)], {}, "us", minimum_score=55)
    assert not selected


def test_wrong_exchange_with_a_live_quote_and_old_history():
    js = """
    const {getTencentHistory} = require('./scripts/stock-fetcher.js');
    getTencentHistory('us','DELL','day',1023,'qfq',async url=>{
      const code = new URL(url).searchParams.get('param').split(',')[0];
      const start = code.endsWith('.OQ') ? '2013-01-01' : '2026-11-01';
      const bars = Array.from({length:40},(_,i)=>[new Date(Date.parse(start)+86400000*i).toISOString().slice(0,10),1,2,3,1,100]);
      bars.push(['2026-12-11',1,3,4,1,100]);
      return JSON.stringify({code:0,data:{[code]:{qfqday:bars}}});
    },'2026-12-11').then(x=>console.log(x.code))
    """
    output = subprocess.check_output(["node", "-e", js], cwd=Path(__file__).resolve().parents[1])
    assert output.strip() == b"usDELL.N"


def test_independent_exits_only(monkeypatch):
    now = bj("2026-12-11 23:30")
    monkeypatch.setattr(protection,"execution_allowed",lambda market: market=="us")
    monkeypatch.setattr(protection.account_store,"account",lambda m: {"cash":10000,"holdings":[
        {"code":"DELL","costPrice":100,"shares":10,"quantity":10}]})
    monkeypatch.setattr(protection,"_fetch_prices",lambda *a,**kw: ({"DELL":89},{},{}))
    monkeypatch.setattr(protection,"effective_configs",lambda *a: ({},{},{"risk":{"hard_stop_pct":-7},"trading":{"lot_size":1}}))
    monkeypatch.setattr(protection,"get_mandate",lambda: {})
    def broker(market, orders, **kwargs):
        assert kwargs["trading_mode"]=="paper" and kwargs["automatic"]
        assert len(orders)==1 and orders[0]["side"]=="SELL" and orders[0]["protection_stage"]=="hard_stop"
        return {"fills":orders,"rejected":[]}
    monkeypatch.setattr(protection,"execute_orders",broker)
    assert protection.check_market("cn",now)["status"]=="disabled"
    assert protection.check_market("us",now-timedelta(hours=2))["status"]=="closed"
    assert protection.check_market("us",now)["fills"][0]["shares"]==10


def test_validation_prioritizes_trade_over_unselected(tmp_path):
    stamp = "2026-12-08T18:00:00+00:00"
    (tmp_path/"validation/screening").mkdir(parents=True)
    (tmp_path/"validation/screening/a.json").write_text(json.dumps({"market":"us","id":"one","observed_at":stamp,
        "cohort":[{"symbol":"AMZN","scored":True,"selected":False}]}))
    (tmp_path/"data").mkdir()
    (tmp_path/"data/portfolio.json").write_text(json.dumps({"accounts":{"us":{"tradeHistory":[
        {"id":"fill-1","code":"V","action":"SELL","date":stamp}]}}}))
    def history(symbol, **kw):
        assert symbol in ("V","SPY")
        return {"adjusted":True,"source":"fixture","data":[
            {"date":"2026-12-08","open":100,"close":101},{"date":"2026-12-09","open":100,"close":103}]}
    summary = validation.collect(tmp_path,now=bj("2026-12-13"),history_loader=history,max_symbols=1)
    coverage = summary["price_collection"]["by_market"]["us"]
    assert coverage["paper_fill:1"]["priced"] == 1 and coverage["screening:1"]["deferred"] == 1


@pytest.mark.parametrize("fill_clock,stamp,enabled,expected", [
    ("2026-12-11 23:30", "2026-12-11 10:29:30", True, 1),
    ("2026-12-11 23:30", "2026-12-11 10:24:59", True, 0),
    ("2026-12-11 23:30", "2026-12-11 10:29:30", False, 0),
    ("2026-12-12 05:00", "2026-12-11 15:59:30", True, 0),
])
def test_paper_broker_rechecks_at_fill_time(tmp_path, monkeypatch, fill_clock, stamp, enabled, expected):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return bj(fill_clock).astimezone(tz)

    clock = bj(fill_clock)
    path = tmp_path / "portfolio.json"
    path.write_text(json.dumps({"accounts": {"us": {"cash": 1000, "holdings": []}}}))
    monkeypatch.setattr(broker, "PORTFOLIO_LOCK", tmp_path / "test.lock")
    monkeypatch.setattr(broker, "datetime", Clock)
    monkeypatch.setattr(protection, "execution_allowed", lambda market, automatic: enabled and automatic)
    result = broker.execute_orders(
        "us", [{"side": "BUY", "symbol": "AAPL", "shares": 1, "reference_price": 100}],
        market_config={"trading": {"lot_size": 1}}, trading_mode="paper",
        now=clock - timedelta(minutes=1), automatic=True, portfolio_path=path,
        mark_prices={"AAPL": 100}, quote_times={"AAPL": stamp})
    account = json.loads(path.read_text(encoding="utf-8"))["accounts"]["us"]
    assert len(result["fills"]) == len(account["tradeHistory"]) == expected
    assert len(result["rejected"]) == 1 - expected
    assert (account["cash"] < 1000) == bool(expected)
