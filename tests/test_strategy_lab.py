"""Strategy lab fixtures only, no network, orders or model calls."""
import csv
from datetime import date, timedelta
import json

import pytest

from engine.strategy_lab.filings import parse_form4, purchases, quarters
from engine.strategy_lab.portfolio import Ledger, cap_weights, competition, exit_reason, portfolios
from engine.strategy_lab.prepare import prepare
from engine.strategy_lab.replay import records, run
from engine.strategy_lab.signals import ARMS, event_branch, fundamentals, snapshot


def calendar(n=82):
    return [(date(2025, 1, 1)+timedelta(days=i)).isoformat() for i in range(n)]


def series(days, drift=.001, sector="test"):
    bars = {}
    for i, day in enumerate(days):
        c = 100*(1+drift)**i
        bars[day] = dict(open=c, close=c, high=c+1, low=c-1, volume=1e6)
    return dict(market="US", kind="stock", industry=sector, bars=bars)


def sample():
    days = calendar()
    stocks = {str(i): series(days, (i-3)*.003, "slow" if i < 3 else "fast") for i in range(6)}
    stocks["6"] = series(days, -.02)
    return stocks, days


def test_independent_choices_and_no_etfs():
    stocks, days = sample()
    stocks["ETF"] = dict(series(days, .04), kind="ETF")
    rows, m = snapshot(stocks, days, 60)
    assert "A" in rows["6"]["signals"] and "B" not in rows["6"]["signals"]
    assert "E" in rows["5"]["signals"] and "B" in rows["5"]["signals"]
    assert "A" not in rows["5"]["signals"]
    assert not rows["ETF"]["signals"] and m["leading_industry"] == "fast"
    assert rows["5"]["reasons"]["F"] == "insufficient_quality"
    assert rows["5"]["reasons"]["D"] == "insufficient_valuation"


def test_future_prices_and_late_filings_cannot_change_the_past():
    stocks, days = sample()
    baseline = list(records(stocks, days, days[60]))
    stocks["5"]["bars"][days[-1]]["close"] *= .01
    stocks["5"]["quarters"] = [dict(end=days[20], disclosed=days[-1], source="revision")]
    changed = list(records(stocks, days, days[60]))
    def before_last(seq):
        return [(name, row) for name, row in seq if row.get("day", days[-1]) < days[-1]]
    assert before_last(changed) == before_last(baseline)
    assert not fundamentals(stocks["5"], days, len(days)-1)


def test_report_dates_revisions_and_coverage():
    days = calendar(1200)
    st = series(days, drift=0)
    st["nominal"] = {d: 100 for d in days}
    st["quarters"] = [dict(period=f"{2025+n}/Q1", end=days[i], disclosed=days[i+10], source="feed",
                           income=20+n, revenue=100+n, gross=45+n, assets=100, cfo=30,
                           leverage=50, eps=2+n*.1) for n, i in enumerate((50, 415, 780, 1145))]
    assert not fundamentals(st, days, 1155)
    result = fundamentals(st, days, 1156)
    assert result["growth"] > 0 and result["report_today"]
    assert result["gpa_change"] > 0 and result["coverage"] > 1
    assert result["own_ratio"] < 1
    st["quarters"][-1]["cfo"] = None
    assert "coverage" not in fundamentals(st, days, 1156)
    st["nominal"][days[780]] *= 10
    st["nominal"][days[415]] *= 10
    assert "own_ratio" not in fundamentals(st, days, 1156)


def test_event_clock_and_consensus():
    f = dict(d1=.03, report_today=True, growth=.1, earnings=.2, margin=.02)
    event = dict(kind="earnings", source="issuer", published="2026-04-10", period="2026Q1",
                 basis="GAAP", estimate_basis="GAAP", estimate_period="2026Q1",
                 actual=2, estimate=1.5, estimated_on="2026-04-10", estimate_source="consensus")
    stock = dict(events=[event])
    def branch():
        return event_branch(stock, "2026-04-13", "2026-04-10", f)
    assert branch() == "report_continuation"
    event["estimated_on"] = "2026-04-09"
    assert branch() == "confirmed_beat"
    event["estimate_basis"] = "adjusted"
    assert branch() == "report_continuation"
    f["d1"] = -.04
    assert branch() == "possible_overreaction"
    event["kind"] = "material_adverse"
    assert branch() == "material_review"


def test_issuer_sector_caps_and_single_net_target():
    rows = {k: dict(issuer=k[0], industry="industry", vol=.01, blocked="") for k in ("xa", "xb", "y", "z")}
    target = cap_weights(dict.fromkeys(rows, .20), rows)
    assert sum(target.values()) == pytest.approx(.4)
    assert target["xa"] + target["xb"] <= .18
    targets = {a: {"xa": .18} for a in ARMS}
    budget = dict.fromkeys(ARMS, 1/6)
    assert portfolios(rows, targets, budget, set())["equal"] == pytest.approx({"xa": .18})
    assert not portfolios(rows, targets, budget, {"x"})["adaptive"]


def test_warmup_and_closed_trade_requirements():
    books = {a: Ledger(a) for a in ARMS}
    for a, b in books.items():
        b.nav = [100+(i if a == "B" else 0) for i in range(127)]
    assert competition(books)[1] == {}
    for a in ("A", "B"):
        books[a].closed = [(i, "X") for i in range(1, 11)]
    weights, scores = competition(books)
    assert set(scores) == {"A", "B"}
    assert sum(weights.values()) == pytest.approx(1)
    assert weights["F"] == pytest.approx(1/6)
    assert weights["A"] < weights["B"] <= 1.25/6
    books["B"].nav.pop()
    assert competition(books)[0]["B"] == pytest.approx(1/6)


def test_ledger_no_close_peek_or_phantom_exits():
    book = Ledger("A")
    book.queue({"s": .18})
    fills, _ = book.mark("1", {"s": {"open": 100, "close": 120}})
    assert fills[0]["price"] == 100.10 and fills[0]["shares"] == 180
    book.queue({})
    assert not book.mark("2", {})[0]
    assert book.stale == 1 and book.pending
    fills, _ = book.mark("3", {"s": {"open": 100}})
    assert fills[0]["price"] == 99.90
    assert book.cash == pytest.approx(100000-36)
    assert book.closed == [(3, "s")]


def test_exit_and_separate_horizons():
    entry = dict(index=65, level=100, branch="breakout")
    features = dict(blocked="", event="", close=96, ma60=80)
    assert exit_reason("B", entry, features, 68, False) == "failed_breakout"
    assert exit_reason("A", entry, features, 70, False) == "expired"
    assert exit_reason("D", entry, features, 70, False) == ""


def test_form4_excludes_grants_derivatives_duplicates_and_amendments():
    transaction = """<nonDerivativeTransaction><transactionDate><value>2025-12-20</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding><transactionAmounts>
      <transactionPricePerShare><value>10.50</value></transactionPricePerShare>
      <transactionShares><value>20</value></transactionShares>
      <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts></nonDerivativeTransaction>"""
    grant = transaction.replace(">P<", ">A<")
    xml = f"""<ownershipDocument><documentType>4</documentType>
      <issuer><issuerTradingSymbol>X</issuerTradingSymbol></issuer>
      <reportingOwner><reportingOwnerId><rptOwnerName>Officer</rptOwnerName></reportingOwnerId></reportingOwner>
      <nonDerivativeTable>{transaction}{grant}</nonDerivativeTable>
      <derivativeTable>{transaction}</derivativeTable></ownershipDocument>"""
    data = parse_form4(xml, accession="0001", accepted="2025-12-22T17:30:00-05:00", source="index")
    assert len(data) == 1 and data[0]["estimated_usd"] == 210
    assert len(purchases(data + data + [dict(data[0], form="4/A")])) == 1
    assert not purchases([dict(data[0], price=0), dict(data[0], transaction="2025-12-24")])


def test_quarterly_cash_only_with_matching_period():
    base = dict(SECURITY_CODE="X", REPORT_DATE="2025-06-30", CURRENCY_ABBR="USD")
    indicators = [dict(base, REPORT_TYPE="2025/Q2", DATE_TYPE_CODE="006",
                       START_DATE="2025-04-01", NOTICE_DATE="2025-08-20")]
    flows = [dict(base, REPORT="2025/Q6", STD_ITEM_CODE="007002", AMOUNT=-200)]
    assert quarters("X", indicators, flows, [])[0]["repurchase_cash_usd"] is None
    flows.append(dict(base, REPORT="2025/Q2", STD_ITEM_CODE="007002", AMOUNT=-80))
    assert quarters("X", indicators, flows, [])[0]["repurchase_cash_usd"] == 80


def test_end_to_end_logs_include_unselected_and_unmatured(tmp_path):
    stocks, days = sample()
    for stock in stocks.values():
        del stock["bars"][days[0]]
    info = run(dict(stocks=stocks, sessions=days), tmp_path, days[60], days[-1])
    assert info["counts"]["shared"] > 0
    assert info["counts"]["screen"] == 7*7*22
    with (tmp_path/"forward.csv").open(encoding="utf-8-sig") as file:
        labels = list(csv.DictReader(file))
    assert any(x["state"] == "skipped" and x["d5"] for x in labels)
    assert all(not x["d1"] for x in labels if x["day"] == days[-1])
    with (tmp_path/"fills.csv").open(encoding="utf-8-sig") as file:
        fills = list(csv.DictReader(file))
    assert min(x["day"] for x in fills) == days[62]
    packets = [json.loads(line) for line in (tmp_path/"research.jsonl").read_text().splitlines()]
    assert len(packets) == len({(p["issuer"], p["day"]) for p in packets})
    with (tmp_path/"attribution.csv").open(encoding="utf-8-sig") as file:
        pnl = list(csv.DictReader(file))
    for book, metrics in info["metrics"].items():
        assert sum(float(x["contribution"]) for x in pnl if x["book"] == book) == pytest.approx(metrics["net"])


def test_prepare_cache_without_financials_or_etfs(tmp_path):
    days = calendar()
    (tmp_path/"prices").mkdir()
    (tmp_path/"prices"/"ZZZ.json").write_text(json.dumps(series(days)))
    universe = {"sessions": days, "stocks": {
        "ZZZ": {"market": "US", "kind": "stock"}, "ZZZ_ETF": {"market": "US", "kind": "ETF"}}}
    (tmp_path/"universe.json").write_text(json.dumps(universe))
    data = prepare(tmp_path)
    assert list(data["stocks"]) == ["ZZZ"]
    assert data["stocks"]["ZZZ"]["quarters"] == []


def test_observation_only_and_material_event_guard():
    stocks, days = sample()
    original = snapshot(stocks, days, 60)
    stocks["6"]["insiders"] = [{"shares": 1_000_000, "price": 50}]
    assert original == snapshot(stocks, days, 60)
    stocks["6"]["events"] = [dict(source="issuer", kind="material_adverse", published=days[59])]
    rows, _ = snapshot(stocks, days, 60)
    assert "A" not in rows["6"]["signals"]
    assert rows["6"]["reasons"]["A"] == "material_review"
    assert "B" in rows["5"]["signals"]


def test_target_ratio_shape_and_holdings_do_not_duplicate():
    stocks, days = sample()
    logs = list(records(stocks, days, days[60]))
    fills = [(row["day"], row["book"], row["symbol"]) for k, row in logs if k == "fills"]
    assert len(fills) == len(set(fills))
    by_book = {row["book"]: row for k, row in logs if k == "metrics"}
    assert by_book["half"]["exposure"] < by_book["equal"]["exposure"]
    assert by_book["adaptive"]["net"] == pytest.approx(by_book["equal"]["net"])
