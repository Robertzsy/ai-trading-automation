"""Canonical data snapshot for the analysis desk.

One cycle = one snapshot.  The snapshot fetches every deterministic source once
(quotes, bars, fundamentals, macro, portfolio, mandate), normalises the payloads into
the documented shapes, records provenance and freshness, and hashes a ``data_version``
that every artifact must reference.

News is the only model-driven source; its standard (url/published_at/retrieved_at/
verified) is enforced when evidence is registered, not here.
"""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from zoneinfo import ZoneInfo

import yaml

logger = logging.getLogger("ai-trading-automation.desk.data")

RULES_PATH = Path(__file__).resolve().parent / "rules" / "data.yaml"
CURRENCY = {"cn": "CNY", "hk": "HKD", "us": "USD", "etf": "CNY"}
MARKET_ZONE = {"cn": "Asia/Shanghai", "hk": "Asia/Hong_Kong", "us": "America/New_York", "etf": "Asia/Shanghai"}


def symbol_code(symbol: str, market: str) -> str:
    from engine.data.providers import resolve_symbol

    raw = str(symbol).strip().upper()
    if market == "us":
        raw = raw.removesuffix(".US").removeprefix("US:")
        if raw and len(raw) <= 10 and all(part and part.isascii() and part.isalpha() for part in raw.split(".")):
            return raw
        raise ValueError(f"invalid us symbol: {symbol}")
    if market == "hk":
        raw = raw.removesuffix(".HK")
    if market == "hk" and raw.removeprefix("HK").isdigit():
        raw = raw.removeprefix("HK").zfill(5)
    if market in ("cn", "etf") and len(raw) == 9 and raw[6:] in (".SH", ".SZ", ".BJ"):
        raw = raw[-2:] + raw[:6]
    try:
        resolved = resolve_symbol(raw, market=market)
    except Exception as error:
        raise ValueError(f"{symbol} does not belong to the {market} market") from error
    code = resolved.code.upper()
    if market == "hk" and not (len(code) == 5 and code.isascii() and code.isdigit()):
        raise ValueError(f"invalid {market} symbol: {symbol}")
    return code


def market_datetime(value: Any, market: str) -> Optional[datetime]:
    text = str(value or "").strip().replace("/", "-")
    if len(text) == 14 and text.isascii() and text.isdigit():
        try:
            parsed = datetime.strptime(text, "%Y%m%d%H%M%S")
        except ValueError:
            return None
    else:
        parsed = _dt(text)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=ZoneInfo(MARKET_ZONE[market])) if parsed.tzinfo is None else parsed


# ── helpers ────────────────────────────────────────────────────────────────
def _date(value: Any) -> Optional[str]:
    text = str(value or "").strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def trading_days_between(start: Optional[str], end: Optional[str]) -> Optional[int]:
    """Weekday count between two ISO dates (exchange holidays are approximated)."""
    if not start or not end:
        return None
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return None
    if last < first:
        return 0
    days = 0
    cursor = first
    while cursor < last:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            days += 1
    return days


def _strip_volatile(value: Any) -> Any:
    """Remove fetch-time fields so the same data gets the same version."""
    volatile = {"fetched_at", "retrieved_at", "attempts", "elapsed_ms", "cached", "updated_at"}
    if isinstance(value, dict):
        return {key: _strip_volatile(item) for key, item in value.items() if key not in volatile}
    if isinstance(value, list):
        return [_strip_volatile(item) for item in value]
    return value


def data_version(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(_strip_volatile(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def load_rules(path: Optional[Path] = None) -> Dict[str, Any]:
    try:
        return yaml.safe_load((path or RULES_PATH).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        logger.warning("desk data rules unavailable; using built-in defaults")
        return {}


# ── normalisers ────────────────────────────────────────────────────────────
def canonical_quote(raw: Mapping[str, Any], *, symbol: str, market: str,
                    bars: Optional[List[Dict[str, Any]]] = None, source: str = "") -> Dict[str, Any]:
    realtime = dict(raw.get("realtime") or {})
    last_bar = (bars or [])[-1] if bars else {}
    observed_at = realtime.get("time")
    if realtime.get("date") and observed_at and len(str(observed_at)) <= 8:
        observed_at = f"{realtime['date']}T{observed_at}"
    observed = market_datetime(observed_at, market)
    last_trade_date = (observed.astimezone(ZoneInfo(MARKET_ZONE[market])).date().isoformat()
                       if observed else _date(last_bar.get("date")))
    return {
        "symbol": symbol,
        "market": market,
        "currency": CURRENCY.get(market, ""),
        "price": realtime.get("price"),
        "prev_close": realtime.get("prev_close"),
        "open": realtime.get("open"),
        "high": realtime.get("high"),
        "low": realtime.get("low"),
        "volume": realtime.get("volume"),
        "amount": realtime.get("amount"),
        "change_pct": realtime.get("change_pct"),
        "pe": realtime.get("pe"),
        "last_trade_date": last_trade_date,
        "observed_at": observed.isoformat() if observed else None,
        "source": source or (raw.get("data_sources") or ["quote provider unspecified"])[0],
        "gaps": list(raw.get("data_gaps") or []),
    }


def canonical_bars(raw: Mapping[str, Any], *, as_of: str | None = None) -> Dict[str, Any]:
    from .decision_checks import number

    rows = []
    for bar in raw.get("data") or []:
        day = _date((bar or {}).get("date"))
        close = (bar or {}).get("close")
        if not day or (as_of and day > as_of) or not number(close) or not close:
            continue
        fields = {key: bar.get(key) if number(bar.get(key)) else None for key in ("open", "high", "low", "volume")}
        rows.append({"date": day, "close": close, **fields})
    rows = sorted({row["date"]: row for row in rows}.values(), key=lambda row: row["date"])
    return {"count": len(rows), "source": raw.get("source") or "", "rows": rows,
            "adjusted": raw.get("adjusted"), "degraded": bool(raw.get("degraded")),
            "warnings": list(raw.get("warnings") or [])}


def canonical_indicators(raw: Mapping[str, Any]) -> Dict[str, Any]:
    return dict(raw.get("indicators") or {})


def canonical_fundamentals(raw: Mapping[str, Any], *, symbol: str, market: str) -> Dict[str, Any]:
    records = []
    for record in raw.get("records") or []:
        metrics = {}
        for name, metric in (record.get("metrics") or {}).items():
            if isinstance(metric, dict):
                metrics[name] = {"value": metric.get("value"), "unit": metric.get("unit"),
                                 "source_field": metric.get("source_field")}
            else:
                metrics[name] = {"value": metric}
        records.append({
            "period_end": _date(record.get("period_end") or record.get("period")),
            "period_start": _date(record.get("period_start")),
            "period_type": record.get("period_type") or "unknown",
            "disclosed_at": _date(record.get("disclosed_at")),
            "currency": record.get("currency") or CURRENCY.get(market, ""),
            "metrics": metrics,
        })
    records.sort(key=lambda row: row.get("period_end") or "", reverse=True)
    return {
        "symbol": symbol,
        "market": market,
        "status": raw.get("status"),
        "provider": raw.get("provider"),
        "fetched_at": raw.get("fetched_at"),
        "cached": bool(raw.get("cached")),
        "latest_report_date": _date(raw.get("latest_report_date")) or (records[0]["period_end"] if records else None),
        "records": records,
        "gaps": list(raw.get("gaps") or []),
    }


def canonical_macro(as_of: str | None = None, *, market: str = "cn",
                    cutoff: datetime | None = None) -> Dict[str, Any]:
    try:
        from engine.macro import latest_brief

        zone = ZoneInfo(MARKET_ZONE[market])
        if cutoff is None and as_of and as_of < datetime.now(zone).date().isoformat():
            cutoff = market_datetime(f"{as_of}T23:59:59.999999", market)
        brief = latest_brief(as_of=as_of, cutoff=cutoff)
        if brief:
            observed = market_datetime(brief.get("available_at"), market)
            day = observed.astimezone(zone).date().isoformat() if observed else brief["date"]
            return {"date": day, "content": brief["content"], "source": "engine.macro"}
    except Exception:  # noqa: BLE001 - macro is optional context
        logger.warning("Macro context unavailable", exc_info=True)
    return {"date": None, "content": "", "source": "engine.macro"}


def canonical_portfolio(market: str, packets: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    from .decision_checks import number

    try:
        from engine.portfolio import account

        payload = account.account(market) or {}
        holdings, values = [], {}
        cash = payload.get("cash")
        priced = number(cash)
        for item in payload.get("holdings") or []:
            symbol = symbol_code(item.get("symbol") or item.get("code"), market)
            quote = (packets or {}).get(symbol, {}).get("quote") or {}
            frozen_mark = quote.get("price")
            price = frozen_mark if frozen_mark is not None else item.get("lastPrice")
            shares = item.get("shares", item.get("quantity"))
            at = quote.get("last_trade_date") if frozen_mark is not None else item.get("lastPriceAt")
            holdings.append({"symbol": symbol, "shares": shares, "price": price, "marked_at": at,
                             "source": quote.get("source") if frozen_mark is not None else "account_last_mark"})
            if number(shares) and number(price) and price and at:
                values[symbol] = values.get(symbol, 0) + shares * price
            else:
                priced = False
        equity = cash + sum(values.values()) if priced else None
        weights = {symbol: value / equity for symbol, value in values.items()} if equity else None
        return {"market": market, "cash": cash, "equity": equity, "holdings": holdings,
                "weights": weights, "source": "engine.portfolio"}
    except Exception:  # noqa: BLE001
        return {"market": market, "cash": None, "holdings": [], "source": "engine.portfolio", "error": "unavailable"}


def canonical_mandate(market: str | None = None) -> Dict[str, Any]:
    try:
        from engine.investment.mandate import get_mandate

        payload = dict(get_mandate() or {})
        if market:
            from engine.config import cfg
            from engine.investment.mandate import effective_configs

            auto, _, market_config = effective_configs(cfg.autonomous, cfg.trading, cfg.market_config(market), payload)
            for key in ("max_position_pct", "max_total_position_pct", "max_order_value_pct",
                        "min_confidence", "max_cycle_turnover_pct", "max_orders_per_cycle"):
                if key in auto:
                    payload[key] = auto[key]
            minimum_cash = market_config.get("risk", {}).get("min_cash_reserve_pct")
            if minimum_cash is not None:
                payload["min_cash_reserve_pct"] = minimum_cash
        return {"profile": payload.get("profile"), "max_position_pct": payload.get("max_position_pct"),
                "min_cash_reserve_pct": payload.get("min_cash_reserve_pct"),
                "min_confidence": payload.get("min_confidence"), "version": payload.get("version"),
                "source": "engine.investment.mandate", "raw": payload}
    except Exception:  # noqa: BLE001
        return {"source": "engine.investment.mandate", "error": "unavailable"}


# ── quality ────────────────────────────────────────────────────────────────
def quality_issues(snapshot: Mapping[str, Any], rules: Optional[Mapping[str, Any]] = None) -> List[Dict[str, str]]:
    config = (rules or load_rules()).get("sources") or {}
    issues: List[Dict[str, str]] = []
    as_of = snapshot.get("as_of")
    for symbol, packet in (snapshot.get("symbols") or {}).items():
        quote = packet.get("quote") or {}
        lag = trading_days_between(quote.get("last_trade_date"), as_of)
        limit = int(((config.get("quote") or {}).get("freshness") or {}).get("max_trading_days", 3))
        if not quote.get("price") or not quote.get("last_trade_date"):
            issues.append({"code": "quote_missing", "severity": "block", "source": "quote", "symbol": symbol,
                           "message": f"{symbol} 缺少最新价"})
        elif lag is not None and lag > limit:
            issues.append({"code": "quote_stale", "severity": "block", "source": "quote", "symbol": symbol,
                           "message": f"{symbol} 行情落后 {lag} 个交易日（阈值 {limit}）"})
        bars = packet.get("bars") or {}
        minimum = int((config.get("bars") or {}).get("min_rows", 60))
        if int(bars.get("count") or 0) < minimum:
            issues.append({"code": "bars_short", "severity": "block", "source": "bars", "symbol": symbol,
                           "message": f"{symbol} 日线仅 {bars.get('count')} 根（阈值 {minimum}）"})
        if quote.get("gaps"):
            issues.append({"code": "quote_gaps", "severity": "warn", "source": "quote", "symbol": symbol,
                           "message": f"{symbol} 行情缺口：{', '.join(quote['gaps'])}"})
        fundamentals = packet.get("fundamentals") or {}
        if fundamentals.get("status") != "ok":
            issues.append({"code": "fundamentals_missing", "severity": "warn", "source": "fundamentals",
                           "symbol": symbol, "message": f"{symbol} 财务不可用"})
        else:
            lag_days = trading_days_between(fundamentals.get("latest_report_date"), as_of)
            max_lag = int(((config.get("fundamentals") or {}).get("freshness") or {}).get("max_period_lag_days", 120))
            if lag_days is not None and lag_days > max_lag:
                issues.append({"code": "fundamentals_stale", "severity": "warn", "source": "fundamentals",
                               "symbol": symbol,
                               "message": f"{symbol} 最新财报期落后 {lag_days} 天（阈值 {max_lag}）"})
            fetched = market_datetime(fundamentals.get("fetched_at"), snapshot["market"])
            max_age = float(((config.get("fundamentals") or {}).get("freshness") or {}).get("max_fetch_age_hours", 24))
            if fetched is not None:
                age_hours = (datetime.now(timezone.utc) - fetched).total_seconds() / 3600
                if age_hours > max_age:
                    issues.append({"code": "fundamentals_stale", "severity": "warn", "source": "fundamentals",
                                   "symbol": symbol, "message": f"{symbol} 财务抓取已 {age_hours:.1f} 小时"})
            if fundamentals.get("gaps"):
                issues.append({"code": "fundamentals_gaps", "severity": "warn", "source": "fundamentals",
                               "symbol": symbol, "message": f"{symbol} 财务缺口：{', '.join(fundamentals['gaps'][:3])}"})
    macro = snapshot.get("macro") or {}
    lag = trading_days_between(macro.get("date"), as_of)
    limit = int(((config.get("macro") or {}).get("freshness") or {}).get("max_age_days", 3))
    if not macro.get("date"):
        issues.append({"code": "macro_stale", "severity": "warn", "source": "macro", "message": "无宏观日报"})
    elif lag is not None and lag > limit:
        issues.append({"code": "macro_stale", "severity": "warn", "source": "macro",
                       "message": f"宏观日报落后 {lag} 个交易日（阈值 {limit}）"})
    return issues


def health(snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    issues = snapshot.get("quality") or []
    blocking = [row for row in issues if row.get("severity") == "block"]
    return {"ok": not blocking, "blocking": blocking, "warnings": [row for row in issues if row.get("severity") != "block"],
            "data_version": snapshot.get("data_version")}


def health_text(snapshot: Mapping[str, Any]) -> str:
    issues = snapshot.get("quality") or []
    blocking = [row for row in issues if row.get("severity") == "block"]
    warnings = [row for row in issues if row.get("severity") != "block"]
    symbols = snapshot.get("symbols") or {}
    parts = []
    for symbol, packet in symbols.items():
        quote = packet.get("quote") or {}
        fundamentals = packet.get("fundamentals") or {}
        parts.append(f"{symbol} 行情 {quote.get('last_trade_date') or '—'} 收 {quote.get('price')}"
                     f"；财务 {fundamentals.get('latest_report_date') or '不可用'}"
                     f"（{fundamentals.get('provider') or '—'}，抓取 {fundamentals.get('fetched_at') or '—'}）")
    state = "可分析" if not blocking else "被阻断"
    text = f"数据版本 {snapshot.get('data_version')}；{state}。" + "；".join(parts)
    if blocking:
        text += "；阻断项：" + "、".join(row["message"] for row in blocking)
    if warnings:
        text += "；提示：" + "、".join(row["message"] for row in warnings[:5])
    return text


# ── evidence seeds ─────────────────────────────────────────────────────────
def report_snapshot_facts(snapshot: Mapping[str, Any], symbols: List[str]) -> List[Dict[str, Any]]:
    """Price and disclosure facts calculated from the exact snapshot used in the cycle."""
    facts = []
    packets = snapshot.get("symbols") or {}
    for symbol in symbols:
        packet = packets.get(symbol) or {}
        quote = packet.get("quote") or {}
        bars = (packet.get("bars") or {}).get("rows") or []
        last_bar = bars[-1] if bars else {}
        records = (packet.get("fundamentals") or {}).get("records") or []
        facts.append({
            "symbol": symbol, "currency": quote.get("currency"),
            "quote": {"price": quote.get("price"), "observed_at": quote.get("observed_at"),
                      "trade_date": quote.get("last_trade_date")},
            "latest_daily_close": {"price": last_bar.get("close"), "trade_date": last_bar.get("date")},
            "financial_disclosure": {"total": len(records),
                                     "with_date": sum(bool(record.get("disclosed_at")) for record in records)},
        })
    return facts


def seed_evidence(snapshot: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Deterministic evidence rows for the core facts every role may cite."""
    rows: List[Dict[str, Any]] = []
    for symbol, packet in (snapshot.get("symbols") or {}).items():
        first = len(rows)
        quote = packet.get("quote") or {}
        if quote.get("price") is not None:
            rows.append({"id": f"EV-DATA-{symbol}-QUOTE", "title": f"{symbol} 最新行情",
                         "source": f"{quote.get('source')}｜{quote.get('last_trade_date')}",
                         "claim": f"报价 {quote.get('price')} {quote.get('currency')}，"
                                  f"涨跌 {quote.get('change_pct')}%，成交量 {quote.get('volume')}",
                         "as_of": quote.get("last_trade_date"), "category": "price_action"})
        indicators = packet.get("indicators") or {}
        mas = indicators.get("mas") or {}
        if mas:
            rows.append({"id": f"EV-DATA-{symbol}-MA", "title": f"{symbol} 均线体系",
                         "source": f"程序计算｜{quote.get('last_trade_date')}",
                         "claim": "；".join(f"{name.upper()} {value}" for name, value in mas.items())
                                  + f"；排列：{indicators.get('ma_alignment')}",
                         "as_of": quote.get("last_trade_date"), "category": "price_action"})
        macd = indicators.get("macd") or {}
        rsi = indicators.get("rsi") or {}
        if macd:
            rows.append({"id": f"EV-DATA-{symbol}-MOMENTUM", "title": f"{symbol} 动量指标",
                         "source": f"程序计算｜{quote.get('last_trade_date')}",
                         "claim": f"MACD DIF {macd.get('dif')} / DEA {macd.get('dea')} / 柱 {macd.get('bar')}；"
                                  f"RSI6 {rsi.get('rsi6')} / RSI14 {rsi.get('rsi14')}",
                         "as_of": quote.get("last_trade_date"), "category": "price_action"})
        boll = indicators.get("boll") or {}
        if boll:
            rows.append({"id": f"EV-DATA-{symbol}-BOLL", "title": f"{symbol} 布林带",
                         "source": f"程序计算｜{quote.get('last_trade_date')}",
                         "claim": f"上轨 {boll.get('upper')} / 中轨 {boll.get('mid')} / 下轨 {boll.get('lower')}；带宽 {boll.get('width')}",
                         "as_of": quote.get("last_trade_date"), "category": "risk"})
        bars = (packet.get("bars") or {}).get("rows") or []
        volume = indicators.get("volume") or {}
        volume_fields = {key: volume[key] for key in ("latest", "ma5", "ma10", "ma20") if volume.get(key) is not None}
        if volume_fields or indicators.get("obv") is not None:
            indicator_day = quote.get("last_trade_date")
            fields = {**volume_fields, "OBV": indicators.get("obv"), "换手": indicators.get("turnover")}
            rows.append({"id": f"EV-DATA-{symbol}-VOLUME", "title": f"{symbol} 量能指标",
                         "source": f"冻结指标｜{quote.get('observed_at') or indicator_day}", "as_of": indicator_day,
                         "claim": "；".join(f"{key} {value}" for key, value in fields.items() if value is not None),
                         "category": "price_action"})
        if len(bars) >= 20:
            closes = [row.get("close") for row in bars if row.get("close") is not None]
            window = bars[-20:]
            high = max(row.get("high") or row.get("close") for row in window)
            low = min(row.get("low") or row.get("close") for row in window)
            rows.append({"id": f"EV-DATA-{symbol}-RANGE", "title": f"{symbol} 20 日区间",
                         "source": f"程序计算｜{bars[-1].get('date')}",
                         "claim": f"20 日高 {round(high, 2)} / 低 {round(low, 2)}；样本 {len(closes)} 根日线",
                         "as_of": bars[-1].get("date"), "category": "risk"})
        fundamentals = packet.get("fundamentals") or {}
        for index, record in enumerate((fundamentals.get("records") or [])[:2]):
            metrics = record.get("metrics") or {}
            picked = []
            for name in ("revenue", "revenue_growth_yoy_pct", "net_income_parent", "net_income_growth_yoy_pct",
                         "gross_margin_pct", "net_margin_pct", "roe_pct", "debt_assets_pct", "eps_basic", "eps_ttm",
                         "cash_flow_operating", "cash_flow_operating_per_share"):
                metric = metrics.get(name)
                if isinstance(metric, dict) and metric.get("value") is not None:
                    picked.append(f"{name} {metric.get('value')} {metric.get('unit') or ''}".strip())
            if not picked:
                continue
            rows.append({"id": f"EV-DATA-{symbol}-FIN-{index}",
                         "title": f"{symbol} 财务 {record.get('period_end')}（{record.get('period_type')}）",
                         "source": f"{fundamentals.get('provider')}｜{record.get('period_end')}"
                                   f"｜披露 {record.get('disclosed_at') or '未提供'}",
                         "claim": "；".join(picked),
                         "as_of": record.get("period_end"), "published_at": record.get("disclosed_at"),
                         "category": "financials"})
        for row in rows[first:]:
            row["symbol"] = symbol
    macro = snapshot.get("macro") or {}
    if macro.get("date"):
        rows.append({"id": "EV-DATA-MACRO", "title": "最新宏观日报",
                     "source": f"宏观日报｜{macro.get('date')}",
                     "claim": str(macro.get("content") or "")[:400],
                     "as_of": macro.get("date"), "category": "macro"})
    if snapshot.get("portfolio", {}).get("weights") is not None:
        rows.append({"id": "EV-DATA-PORTFOLIO", "title": "冻结账户权重",
                     "source": "engine.portfolio", "claim": "组合权重取自本轮账户快照。",
                     "as_of": snapshot["as_of"], "category": "portfolio"})
    return rows


# ── builder ────────────────────────────────────────────────────────────────
class DataSources:
    """Thin indirection so tests can inject deterministic sources."""

    def quote(self, symbol: str) -> Mapping[str, Any]:
        from engine.data import fetcher

        return fetcher.snapshot(symbol, timeout=90)

    def bars(self, symbol: str, lookback: int = 60) -> Mapping[str, Any]:
        from engine.data import fetcher

        return fetcher.history(symbol, lookback=lookback, timeout=90)

    def fundamentals(self, market: str, symbol: str, *, force_refresh: bool = True) -> Mapping[str, Any]:
        from engine.data.fundamentals import fetch_fundamentals

        return fetch_fundamentals(market, symbol, force_refresh=force_refresh)


def build_snapshot(market: str, symbols: Iterable[str], as_of: str, *,
                   sources: Optional[DataSources] = None, rules: Optional[Mapping[str, Any]] = None,
                   lookback: int = 60, historical: bool = False, cutoff_at: str | None = None) -> Dict[str, Any]:
    from .decision_checks import number

    sources = sources or DataSources()
    rules = rules or load_rules()
    cutoff = market_datetime(cutoff_at, market)

    def collect(symbol):
        provider_code = "US" + symbol if market == "us" and symbol.startswith("US") else symbol
        raw_quote = {}
        if not historical:
            try:
                raw_quote = sources.quote(provider_code)
            except Exception:
                raw_quote = {"data_gaps": ["quote fetch failed"]}
        try:
            raw_bars = sources.bars(provider_code, 0 if historical else lookback)
        except Exception:
            raw_bars = {"data": [], "source": "", "warnings": ["history fetch failed"]}
        try:
            force = not historical and (rules.get("sources", {}).get("fundamentals", {}).get("refresh") == "force")
            raw_fundamentals = sources.fundamentals(market, provider_code, force_refresh=force)
        except Exception as error:
            raw_fundamentals = {"status": "unavailable", "provider": None, "records": [],
                                "gaps": [f"fundamentals fetch failed ({type(error).__name__})"]}
        bars = canonical_bars(raw_bars, as_of=as_of)
        if historical and lookback:
            bars["rows"] = bars["rows"][-(lookback + 1):]
            bars["count"] = len(bars["rows"])
        quote = canonical_quote(raw_quote, symbol=symbol, market=market)
        observed = market_datetime(quote["observed_at"], market)
        if (not number(quote["price"]) or not quote["price"] or observed is None
                or observed.astimezone(ZoneInfo(MARKET_ZONE[market])).date().isoformat() > as_of
                or (cutoff and observed > cutoff)):
            last_bar = (bars["rows"] or [{}])[-1]
            quote = canonical_quote({}, symbol=symbol, market=market, source=bars["source"] or "unavailable")
            quote.update({"price": last_bar.get("close"), "last_trade_date": last_bar.get("date"),
                          "gaps": ["quote unavailable at cutoff; using the last eligible daily close"]})
            indicators = {}
        else:
            indicators = canonical_indicators(raw_quote)
        fundamentals = canonical_fundamentals(raw_fundamentals, symbol=symbol, market=market)
        records = fundamentals["records"]
        eligible = [row for row in records if row["period_end"] and row["period_end"] <= as_of
                    and (row["disclosed_at"] <= as_of if row["disclosed_at"] else not historical)]
        if records != eligible:
            fundamentals["gaps"].append("reports with a future or unverified historical disclosure were excluded")
            fundamentals["records"] = eligible
            fundamentals["latest_report_date"] = eligible[0]["period_end"] if eligible else None
            if not eligible:
                fundamentals["status"] = "unavailable"
        return symbol, {"quote": quote, "bars": bars, "indicators": indicators, "fundamentals": fundamentals}

    with ThreadPoolExecutor(max_workers=4) as pool:
        packets = dict(pool.map(collect, dict.fromkeys(symbols)))
    portfolio = ({"market": market, "weights": None, "holdings": [], "error": "historical account unavailable"}
                 if historical else canonical_portfolio(market, packets))
    snapshot = {
        "schema_version": int(rules.get("schema_version") or 1),
        "as_of": as_of,
        "market": market,
        "symbols": packets,
        "macro": canonical_macro(as_of, market=market, cutoff=cutoff),
        "portfolio": portfolio,
        "mandate": canonical_mandate(market),
    }
    if historical:
        snapshot["historical"] = True
    if cutoff_at:
        snapshot["cutoff_at"] = cutoff_at
    # Quality messages embed fetch-time ages, so keep them out of the version hash:
    # the same data must get the same data_version regardless of when it was fetched.
    snapshot["data_version"] = data_version(snapshot)
    snapshot["quality"] = quality_issues(snapshot, rules)
    return snapshot
