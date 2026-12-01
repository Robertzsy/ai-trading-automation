"""Usage accounting: per role/turn token and cache telemetry.

Soft limits are intentionally empty by default — the desk records and reports, it does
not block.  Set ``policy.budget.soft_limits`` later if a hard conversation is needed.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional

from . import storage

# Peak/off-peak DeepSeek Flash prices (CNY per million tokens); estimates only.
PEAK = {"cached": 0.04, "miss": 2.0, "output": 8.0}
OFF_PEAK = {"cached": 0.02, "miss": 1.0, "output": 4.0}


def normalize(usage: Dict[str, Any]) -> Dict[str, int]:
    usage = usage or {}
    cached = int(usage.get("cache_read_input_tokens") or usage.get("cacheReadTokens")
                 or usage.get("prompt_cache_hit_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or usage.get("cacheWriteTokens") or 0)
    base = usage.get("input_tokens")
    if base is None:
        base = usage.get("inputTokens")
    if base is None:
        base = max(0, int(usage.get("prompt_tokens") or 0) - cached - write)
    output = int(usage.get("output_tokens") or usage.get("outputTokens")
                 or usage.get("completion_tokens") or 0)
    # The shared search provider uses the normalized meter contract, whose
    # input_tokens already includes cache reads and writes.
    if "cache_read_tokens" in usage:
        prompt = int(usage.get("input_tokens") or 0)
        cached = int(usage.get("cache_read_tokens") or 0)
    else:
        prompt = int(base) + cached + write
    return {"prompt": prompt, "cached": cached, "uncached": max(0, prompt - cached), "output": output}


def record(cycle_id: str, *, role: str, turn: str, usage: Dict[str, Any], model: str = "") -> Dict[str, Any]:
    row = {"role": role, "turn": turn, "model": model, **normalize(usage)}
    storage.append_usage(cycle_id, row)
    return row


def _cost(rows: Iterable[Dict[str, Any]], prices: Dict[str, float]) -> float:
    total = 0.0
    for row in rows:
        total += row.get("cached", 0) / 1e6 * prices["cached"]
        total += row.get("uncached", 0) / 1e6 * prices["miss"]
        total += row.get("output", 0) / 1e6 * prices["output"]
    return round(total, 6)


def summary(cycle_id: str) -> Dict[str, Any]:
    return summarize(storage.read_usage(cycle_id))


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    totals = {key: sum(int(row.get(key) or 0) for row in rows)
              for key in ("prompt", "cached", "uncached", "output")}
    by_role: Dict[str, Dict[str, int]] = defaultdict(lambda: {"prompt": 0, "cached": 0, "uncached": 0, "output": 0})
    by_turn: Dict[str, Dict[str, int]] = defaultdict(lambda: {"prompt": 0, "cached": 0, "uncached": 0, "output": 0})
    for row in rows:
        for bucket in (by_role[row.get("role") or "unknown"], by_turn[row.get("turn") or "unknown"]):
            for key in ("prompt", "cached", "uncached", "output"):
                bucket[key] += int(row.get(key) or 0)
    searches = [row for row in rows if row.get("channel") == "search"]
    models = [row for row in rows if row.get("channel") != "search"]
    return {
        "requests": len(rows),
        "totals": totals,
        "cache_hit_pct": round(100.0 * totals["cached"] / totals["prompt"], 2) if totals["prompt"] else None,
        "cost_estimate_peak": _cost(rows, PEAK),
        "cost_estimate_off_peak": _cost(rows, OFF_PEAK),
        "by_role": dict(by_role),
        "by_turn": dict(by_turn),
        "by_channel": {
            channel: {"requests": len(group), "cost_estimate_peak": _cost(group, PEAK),
                      "cost_estimate_off_peak": _cost(group, OFF_PEAK)}
            for channel, group in (("model", models), ("search", searches))
        },
        "native_searches_reported": sum(row.get("native_searches") or 0 for row in searches),
    }


def warnings(cycle_id: str, rules_policy: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    limits = ((rules_policy or {}).get("budget") or {}).get("soft_limits") or {}
    if not limits:
        return []
    totals = summary(cycle_id)["totals"]
    rows = []
    for name, limit in limits.items():
        used = totals.get(name)
        if used is not None and limit and used >= limit:
            rows.append({"limit": name, "used": used, "threshold": limit})
    return rows
