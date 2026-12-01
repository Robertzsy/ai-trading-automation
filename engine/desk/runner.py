"""Scheduler runner for the analysis desk.

The scheduler expects a blocking cycle runner; the desk itself is asynchronous, so
this runner starts a desk cycle, waits for a terminal state and folds the final
artifact into the shape the scheduler already understands (report_text/decisions).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .bridge import engine_address

logger = logging.getLogger("ai-trading-automation.desk")

TERMINAL = {"completed", "escalated", "failed", "cancelled", "interrupted"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _enabled() -> bool:
    return os.getenv("DESK_RUNNER", "").strip().lower() in {"1", "true", "on", "yes"}


def _symbols(market: str) -> List[str]:
    try:
        from engine.screening.engine import latest_screening

        latest = latest_screening(market, for_research=True) or {}
        return list(dict.fromkeys(str(item).upper() for item in latest.get("research_symbols") or []))[:8]
    except Exception:  # noqa: BLE001 - screening is optional for a manual round
        logger.debug("desk runner: screening unavailable", exc_info=True)
        return []


class DeskClient:
    """The scheduler and the UI submit to the same owner process."""

    def _request(self, path, *, query=None, **payload):
        url = engine_address().rstrip("/") + "/api/desk/" + path
        if query:
            url += "?" + urlencode(query)
        request = Request(url, data=json.dumps(payload).encode("utf-8") if payload else None, headers={
            "Content-Type": "application/json",
            "X-ATA-Token": os.getenv("ATA_ACCESS_TOKEN") or os.getenv("IA_ACCESS_TOKEN") or "",
        })
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def start_cycle(self, **payload):
        return self._request("run", **payload)

    def status(self, cycle_id):
        return self._request("status", query={"cycle_id": cycle_id})

    def artifacts(self, cycle_id):
        return self._request("artifacts", query={"cycle_id": cycle_id})["artifacts"]

    def cancel(self, cycle_id):
        return self._request("cancel", cycle_id=cycle_id)


def create_runner(service: Any = None) -> Callable[[str, str, Mapping[str, Any]], Dict[str, Any]]:
    desk = service or DeskClient()

    def runner(market: str, cycle_type: str, context: Mapping[str, Any]) -> Dict[str, Any]:
        symbols = list(context.get("symbols") or _symbols(market))
        if not symbols:
            return {"status": "skipped", "reason": "desk_no_symbols",
                    "error": "分析台没有可研究的标的（选股与持仓都为空）"}
        label = str(context.get("label") or cycle_type)
        scheduled_at = context.get("scheduled_at")
        key = f"{market}:{cycle_type}:{label}:{scheduled_at or _now().date()}"
        cycle_id = "cyc-scheduled-" + hashlib.sha256(key.encode()).hexdigest()[:32]
        started = desk.start_cycle(market=market, symbols=symbols, cycle_id=cycle_id,
                                   symbols_source="user" if context.get("symbols") else "screening",
                                   label=label, submit=False)
        cycle_id = started["cycle_id"]
        timeout = float(os.getenv("DESK_CYCLE_TIMEOUT", "2400"))
        deadline = time.monotonic() + timeout
        status = desk.status(cycle_id)
        while status["cycle"]["status"] not in TERMINAL and time.monotonic() < deadline:
            time.sleep(1.0)
            status = desk.status(cycle_id)
        if status["cycle"]["status"] not in TERMINAL:
            status = desk.cancel(cycle_id)
        final = None
        for row in desk.artifacts(cycle_id):
            if row.get("name") == "final_decision":
                final = row.get("artifact") or {}
        completed = status["cycle"]["status"] == "completed" and final is not None
        escalation = status.get("escalation") or {}
        return {
            "status": "generated" if completed else "error",
            "reason": "desk_completed" if completed else status["cycle"]["status"],
            "error": None if completed else str(escalation.get("reason") or "desk cycle did not complete")[:500],
            "report_text": (final or {}).get("summary") or "",
            "decisions": (final or {}).get("decisions") or [],
            "screening": {"selected_symbols": symbols},
            "mandate": {},
            "execution": {"fills": [], "rejected": []},
            "warnings": [f"desk_cycle={cycle_id}", f"desk_cache={status['usage']['cache_hit_pct']}%"],
            "desk_cycle_id": cycle_id,
            "desk_status": status["cycle"]["status"],
            "degraded_mode": False,
        }

    return runner


def install_desk_runner(service: Any = None) -> bool:
    """Register the desk runner on the scheduler; False lets the caller fall back."""
    if not _enabled():
        logger.info("[DESK] scheduled desk rounds are opt-in")
        return False
    from engine.scheduler import set_cycle_runner

    set_cycle_runner(create_runner(service))
    logger.info("[DESK] cycle runner installed")
    return True
