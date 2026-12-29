from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from engine.data import providers
from engine.data.providers import AdjustedDataUnavailable, ProvidersExhausted, SymbolNotSupported
from engine.subprocess_utils import decode_subprocess_output, hidden_subprocess_kwargs

ROOT = Path(__file__).resolve().parent.parent.parent
FETCHER_JS = ROOT / "scripts" / "stock-fetcher.js"

logger = logging.getLogger("ai-trading-automation.data.fetcher")


def _run_node(args: List[str], *, timeout: int = 50) -> Any:
    p = subprocess.run(
        ["node", str(FETCHER_JS)] + args,
        cwd=str(ROOT),
        capture_output=True,
        timeout=timeout,
        **hidden_subprocess_kwargs(),
    )
    stdout = decode_subprocess_output(p.stdout)
    stderr = decode_subprocess_output(p.stderr)
    if p.returncode != 0:
        raise RuntimeError(f"fetcher.js error: {stderr.strip()}")
    return json.loads(stdout)


def realtime(symbol: str, *, timeout: int = 30) -> Dict[str, Any]:
    return _run_node(["realtime", symbol], timeout=timeout)


def history(
    symbol: str,
    *,
    lookback: int = 0,
    timeout: int = 50,
    period: str = "day",
    strict_adjust: Optional[bool] = None,
    allow_degraded: bool = True,
) -> Dict[str, Any]:
    """Return the K-line series for ``symbol``.

    Backward compatible with the historical Node-only implementation: the
    ``code``/``market``/``count``/``data``/``indicators`` fields keep their
    meaning (``count`` is the number of bars the source holds, ``data`` is
    truncated to the last ``lookback + 1`` bars), and an unrecoverable provider
    failure still yields ``{"error": ...}`` instead of raising, because callers
    such as the HTTP API spread the result straight into a response.

    New fields describe where the data came from: ``source``
    (``akshare:em`` / ``akshare:sina`` / ``node:tencent`` / ``node:sina``),
    ``adjusted`` (``True`` == qfq), ``degraded``, ``instrument``, ``period``,
    ``warnings``, ``attempts`` (per-tier failure reasons) and ``elapsed_ms``.

    ``strict_adjust`` (default from ``IA_REQUIRE_ADJUSTED``) refuses to return
    raw (不复权) bars; without it a raw payload is still returned but is flagged
    in ``warnings`` and logged at WARNING level so no caller consumes it
    silently.
    """

    try:
        return providers.fetch_history(
            symbol,
            period=period,
            lookback=lookback,
            timeout=timeout,
            strict_adjust=strict_adjust,
            allow_degraded=allow_degraded,
        )
    except SymbolNotSupported as exc:
        # Legacy contract: an unknown code produced {"error": "无效代码"}.
        return {"error": str(exc)}
    except AdjustedDataUnavailable as exc:
        if strict_adjust:
            raise
        # strict mode came from the environment, not from the caller: keep the
        # legacy dict contract and explain why nothing was returned.
        return _error_payload(symbol, exc, adjusted=None)
    except ProvidersExhausted as exc:
        return _error_payload(symbol, exc, adjusted=None)
    except Exception as exc:  # noqa: BLE001 - never break a caller's request path
        logger.warning("K线获取失败 %s: %s", symbol, exc)
        return _error_payload(symbol, exc, adjusted=None)


def _error_payload(symbol: str, exc: Exception, *, adjusted: Optional[bool]) -> Dict[str, Any]:
    warnings: List[str] = []
    attempts: List[Dict[str, str]] = []
    if isinstance(exc, ProvidersExhausted):
        attempts = [{"source": source, "error": str(error)} for source, error in exc.attempts]
        warnings = [str(error) for _, error in exc.attempts]
    else:
        warnings = [str(exc)]
    logger.warning("K线获取失败 %s: %s", symbol, exc)
    return {
        "error": str(exc),
        "code": str(symbol),
        "count": 0,
        "data": [],
        "indicators": {},
        "source": None,
        "adjusted": adjusted,
        "degraded": True,
        "warnings": warnings,
        "attempts": attempts,
    }


def _us_fallback(symbol, quote, *, now, strategy, timeout):
    """Rebuild a missing daily series, never substitute a cached live quote."""
    from engine.paths import runtime_dir
    from engine.strategy_lab.live import sessions
    from engine.strategy_lab.signals import bar_ok
    from engine.data.providers.indicators import compute_all_indicators

    days = sessions(now)
    if len(days) != 61 or not quote.get("price"):
        return None

    def checked(payload):
        if payload.get("adjusted") is not True:
            return None
        bars = [b for b in payload["data"] if b["date"] <= days[-1]]
        if ([b["date"] for b in bars[-61:]] != days or not all(map(bar_ok, bars[-61:]))):
            return None
        stamp = re.sub(r"\D", "", str(quote.get("time") or ""))[:8]
        if stamp < days[-1].replace("-", ""):
            return None
        mark = quote.get("price" if stamp == days[-1].replace("-", "") else "prev_close")
        if not mark or not abs(float(mark)/float(bars[-1]["close"])-1) <= .005:
            return None
        result = dict(realtime=quote, history=bars[-65 if strategy else -60:],
                      indicators=compute_all_indicators(bars, quote), history_source=payload["source"])
        if strategy:
            result["adjusted_closes"] = {b["date"]: b["close"] for b in bars}
        return result

    try:
        path = runtime_dir()/"strategy-prices-us"/(symbol+".json")
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached["symbol"] == symbol and cached["source"] == "akshare:sina":
            result = checked(cached)
            if result:
                return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return checked(history(symbol, lookback=1023, timeout=min(15, timeout), strict_adjust=True))


def snapshot(symbol: str, *, timeout: int = 45, strategy: bool = False) -> Dict[str, Any]:
    from engine.server_mode import is_server_mode
    server_us = is_server_mode() and re.fullmatch(r"[A-Z]{1,6}(?:\.[A-Z])?", symbol)
    try:
        payload = _run_node(["snapshot", symbol] + (["--strategy"] if strategy else []), timeout=timeout)
    except (subprocess.TimeoutExpired, RuntimeError, ValueError):
        if not server_us:
            raise
        payload = {"error": "US snapshot unavailable"}
    if server_us and len(payload.get("history") or []) < (61 if strategy else 60):
        try:
            quote = payload.get("realtime") or realtime(symbol, timeout=min(timeout, 10))
            recovered = _us_fallback(symbol, quote, now=datetime.now(timezone.utc), strategy=strategy, timeout=timeout)
            if recovered:
                payload = recovered
        except Exception as exc:
            logger.warning("US snapshot fallback unavailable %s: %s", symbol, type(exc).__name__)
    # The Node/Tencent snapshot frequently loses amount/PE (and derives a bogus
    # 52-week low). Fill those gaps from the optional keyed sources; a missing
    # key or quota leaves the payload untouched and records the gap instead.
    try:
        from engine.data.external_quotes import enrich_snapshot

        if isinstance(payload, dict):
            payload = enrich_snapshot(symbol, payload)
    except Exception as exc:  # noqa: BLE001 - enrichment must never break a snapshot
        logger.warning("snapshot enrichment skipped for %s: %s", symbol, exc)
    return payload


def search(keyword: str, *, timeout: int = 30) -> List[Dict[str, Any]]:
    return _run_node(["search", keyword], timeout=timeout)


def market_list(market: str, *, limit: int = 0, timeout: int = 50) -> Dict[str, Any]:
    """Return a market security list; ``limit=0`` requests the full market."""

    normalized = str(market or "").strip().lower()
    if normalized not in {"cn", "hk", "us", "etf"}:
        raise ValueError(f"unsupported market: {market}")
    requested = int(limit)
    bounded_limit = max(10, min(50_000, requested)) if requested > 0 else 0
    payload = _run_node(["market-list", normalized, str(bounded_limit)], timeout=timeout)
    if not isinstance(payload, dict):
        raise RuntimeError("market-list returned a non-object response")
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    if not isinstance(payload.get("data"), list):
        raise RuntimeError("market-list response is missing data")
    return payload


def get_close_prices(symbol: str, lookback: int = 0) -> List[float]:
    h = history(symbol, lookback=lookback)
    data = h.get("data", [])
    prices = [float(d["close"]) for d in data if d.get("close")]
    return prices[-lookback:] if lookback else prices
