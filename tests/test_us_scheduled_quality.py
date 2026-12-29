"""Offline release checks for US scheduled paper research."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from engine.screening import us_quotes as quotes, daily_signals, rotation
from engine.screening.comparison import advance, new_plan


NOW = datetime(2026, 12, 28, 11, 0, tzinfo=ZoneInfo("America/New_York"))


def sample(**fields):
    return dict(dict(price=101, prev_close=100, change_pct=1, currency="USD",
                     volume=15000, amount=1515000, cap=500, time=NOW.isoformat()), **fields)


def test_stale_listing_cannot_supply_prices_and_unverified_quotes_block_exposure():
    identities = [dict(symbol=s, price=200, change_pct=-9, amount=50) for s in "ABCDE"]
    feed = {s: sample() for s in "ABCD"}
    rows, stats = quotes.refresh(identities, NOW, loader=lambda batch: feed)
    assert not stats["blocked"] and stats["valid"] == 4
    assert rows[0]["price"] == 101 and rows[0]["change_pct"] == 1 and rows[0]["amount"] == 1515000
    feed["A"] = sample(change_pct=-5)
    rows, stats = quotes.refresh(identities, NOW, loader=lambda batch: feed)
    assert stats["blocked"] and stats["errors"] == {"missing_quote":1, "inconsistent_return":1}
    assert [r["symbol"] for r in rows] == list("BCD")


def test_half_day_and_bad_session_times():
    holiday = NOW.replace(day=25)
    assert quotes.price_fields(sample(time="2026-12-24 13:00:02"), holiday)["price"] == 101
    for row in (sample(time="2026-12-24 13:00:01"), sample(time="2026-12-28 10:54:59"),
                sample(currency="HKD"), sample(prev_close=0), sample(price="nan")):
        with pytest.raises(ValueError):
            quotes.price_fields(row,NOW)
    with pytest.raises(ValueError):
        quotes.price_fields(sample(time="2026-12-24 12:00:00"), holiday)


def test_research_lanes_and_issuer_deduplication():
    rows = [dict(symbol=s,price=110,change_pct=1,quality_score=70,issuer=daily_signals.issuer(s))
            for s in ("GOOG","GOOGL","TEST","LOW")]
    rows[-1].update(quality_score=54, review_signal="watch_crossed")
    lanes = quotes.lanes(rows,4,{},lambda row:0,{"TEST":{}},{})
    assert lanes[0]["symbol"] == "TEST" and lanes[0]["discovery_group"] == "recheck"
    _, picked = daily_signals.rank_and_select(rows,{},"us",limit=4,history={},minimum_score=55)
    assert {r["symbol"] for r in picked} == {"GOOG","TEST"}
    _, held = daily_signals.rank_and_select(rows,{},"us",limit=4,history={},held=["GOOGL"],minimum_score=55)
    assert [r["symbol"] for r in held] == ["TEST"]


def test_post_sale_recovery_requires_previous_close_and_is_consumed_once():
    sale=dict(action="SELL",price=100,code="CC",date=NOW.replace(day=23).isoformat())
    exits=rotation.exit_reviews(NOW,[],[],[sale])
    assert exits["CC"]["age"] == 2
    for prev,expected in [(99,""),(101,"exit_recovered")]:
        row=dict(symbol="CC",price=102,prev_close=prev)
        rotation.add_rechecks([row],{"CC":{}},{},{},exits,{"CC":{"realtime":sample()}},NOW)
        assert row["review_signal"]==expected
    done=dict(status="completed",scheduled_slot=True,symbols=["CC"],completed_at=NOW.isoformat())
    assert rotation.exit_reviews(NOW,[],[done],[sale])=={}
    assert rotation.exit_reviews(NOW,["CC"],[],[sale])=={}


def test_breakout_at_old_target_only_creates_a_research_request():
    s=NOW-timedelta(minutes=5)
    plan=new_plan(dict(symbol="ABC",watch_direction="above",watch_trigger=101,watch_expiry_days=2,
                       upside_target=101,entry_review={"price":99}),"old",s.isoformat())
    item=advance(plan,sample(),NOW)
    assert item["state"]=="queued" and item["needs_new_target"]
    assert not item.get("action")
