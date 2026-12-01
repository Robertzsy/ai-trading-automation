"""Checks over normalized prices, account weights and accepted risk decisions."""
from __future__ import annotations

import math
from typing import Any

from engine.trading.prices import normalize_buy_limit

ACTIONS = ("BUY", "SELL", "HOLD", "WATCH")
_PERCENT_LIMITS = (
    "max_position_pct", "max_total_position_pct", "min_cash_reserve_pct",
    "max_cycle_turnover_pct", "max_order_value_pct",
)
_TOLERANCE = 1e-6


def number(value: Any, *, minimum: float = 0, maximum: float | None = None) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        and value >= minimum and (maximum is None or value <= maximum)
    )


def mandate_ratios(payload: dict, *, already_ratios: bool = False) -> dict:
    """The live mandate contract stores percentages such as 12 for 12%."""
    divisor = 1 if already_ratios else 100
    result = {key: payload[key] / divisor for key in _PERCENT_LIMITS
              if number(payload.get(key), maximum=divisor)}
    if number(payload.get("min_confidence"), maximum=1):
        result["min_confidence"] = payload["min_confidence"]
    if number(payload.get("max_orders_per_cycle")):
        result["max_orders_per_cycle"] = payload["max_orders_per_cycle"]
    for key in ("profile", "objective", "risk_policy_version", "version"):
        if key in payload:
            result[key] = payload[key]
    result["weight_unit"] = "ratio"
    return result


def _weight_bounds(row: dict, weights: dict | None, mandate: dict) -> list[str]:
    target, action, symbol = row.get("target_weight"), row.get("action"), row.get("symbol")
    if action not in ACTIONS or not number(target, maximum=1):
        return [f"{symbol} requires a supported action and a finite target_weight in [0, 1]"]
    current = weights.get(symbol, 0) if weights is not None else None
    failures = []
    if current is not None:
        if action in ("HOLD", "WATCH") and abs(target - current) > _TOLERANCE:
            failures.append(f"{symbol} {action} must preserve the current position weight {current:.6f}")
        if action == "BUY" and target <= current + _TOLERANCE:
            failures.append(f"{symbol} BUY requires increasing the current position")
        if action == "SELL" and target >= current - _TOLERANCE:
            failures.append(f"{symbol} SELL requires reducing the current position")
    if action == "BUY" and target > mandate.get("max_position_pct", 1) + _TOLERANCE:
        failures.append(f"{symbol} BUY exceeds the mandate's position limit")
    if action in ("BUY", "SELL"):
        confidence = row.get("confidence")
        if not number(confidence, minimum=mandate.get("min_confidence", 0), maximum=1):
            failures.append(f"{symbol} {action} is below the required confidence or missing it")
    return failures


def check_trade(artifact: dict, snapshot: dict, mandate: dict) -> list[str]:
    symbol = artifact["symbol"]
    quote = snapshot["symbols"][symbol]["quote"]
    price = quote.get("price")
    failures = _weight_bounds(artifact, snapshot.get("portfolio", {}).get("weights"), mandate)
    if not number(price) or not price:
        return failures + [f"{symbol} has no positive frozen quote"]
    if artifact.get("currency") != quote.get("currency"):
        failures.append(f"{symbol} currency must match the frozen quote")
    upside, stop = artifact.get("upside_target"), artifact.get("downside_stop")
    if not number(upside, minimum=price) or not number(stop, maximum=price) or stop == 0:
        return failures + [f"{symbol} needs an upside target at or above the quote and a positive stop at or below it"]
    upside_return = upside / price - 1
    downside = stop / price - 1
    for horizon in ("20d", "60d"):
        probability = artifact.get(f"probability_up_{horizon}")
        actual = artifact.get(f"expected_return_{horizon}")
        if not number(probability, maximum=1) or not number(actual, minimum=-1):
            failures.append(f"{symbol} has an invalid {horizon} probability or expected return")
        elif abs(actual - (probability * upside_return + (1 - probability) * downside)) > 0.0005:
            failures.append(f"{symbol} expected_return_{horizon} does not match the frozen price and scenarios")
    actual_downside = artifact.get("downside_20d")
    if not number(actual_downside, minimum=-1, maximum=0) or abs(actual_downside - downside) > 0.0005:
        failures.append(f"{symbol} downside_20d does not match the frozen price and stop")
    return failures


def check_decisions(artifact: dict, symbols: list[str], snapshot: dict, mandate: dict) -> list[str]:
    rows = artifact["decisions"]
    actual = [row.get("symbol") for row in rows]
    if sorted(actual, key=str) != sorted(symbols):
        return ["decisions must contain each researched symbol exactly once"]
    weights = snapshot.get("portfolio", {}).get("weights")
    failures = [failure for row in rows for failure in _weight_bounds(row, weights, mandate)]
    if failures:
        return failures
    target = {**(weights or {}), **{row["symbol"]: row["target_weight"] for row in rows}}
    total = sum(target.values())
    if total > 1 + _TOLERANCE:
        failures.append("combined target weights exceed 100%")
    changes = [row for row in rows if row["action"] in ("BUY", "SELL")]
    if any(row["action"] == "BUY" for row in changes):
        if total > mandate.get("max_total_position_pct", 1) + _TOLERANCE:
            failures.append("combined target weights exceed the mandate's total position limit")
        if 1 - total < mandate.get("min_cash_reserve_pct", 0) - _TOLERANCE:
            failures.append("cash would be below the mandate's minimum reserve")
    if weights is not None:
        turnover = sum(abs(target[symbol] - weights.get(symbol, 0)) for symbol in target)
        if turnover > mandate.get("max_cycle_turnover_pct", 1) + _TOLERANCE:
            failures.append("combined target weights exceed the mandate's turnover limit")
        if "cash_pct" in artifact and abs(artifact["cash_pct"] - (1 - total)) > 0.005:
            failures.append("cash_pct does not match the projected weights including existing positions")
        if "turnover_pct" in artifact and abs(artifact["turnover_pct"] - turnover) > 0.005:
            failures.append("turnover_pct does not match the projected changes")
    return failures


def check_reviewed_allocation(decisions: list[dict], accepted: list[dict]) -> list[str]:
    changes = [row for row in decisions if row["action"] in ("BUY", "SELL")]
    if not changes:
        return []
    if not any(row["name"] == "risk_view" for row in accepted):
        return ["allocation changes require an accepted independent risk view"]
    draft = next(row["artifact"] for row in accepted if row["name"] == "portfolio_draft")
    reviewed = {(row["symbol"], row["action"]): row["target_weight"] for row in draft["decisions"]}
    failures = []
    for row in changes:
        bound = reviewed.get((row["symbol"], row["action"]))
        direction = 1 if row["action"] == "BUY" else -1
        if bound is None or direction * (row["target_weight"] - bound) > _TOLERANCE:
            failures.append(f"{row['symbol']} {row['action']} exceeds the independently reviewed proposal")
    return failures


def check_risk(artifact: dict, symbols: list[str]) -> list[str]:
    constraints = artifact["constraints"]
    if sorted(row["symbol"] for row in constraints) != sorted(symbols):
        return ["risk constraints must contain each researched symbol exactly once"]
    failures = []
    for row in constraints:
        if row["min_target_weight"] > row["max_target_weight"] or not row["allowed_actions"]:
            failures.append(f"{row['symbol']} has contradictory risk constraints")
        if "max_buy_price" in row:
            try:
                normalize_buy_limit(row["max_buy_price"])
            except ValueError as error:
                failures.append(f"{row['symbol']}: {error}")
    for veto in artifact["hard_vetoes"]:
        if veto["symbol"] not in symbols:
            failures.append(f"hard veto references an unresearched symbol {veto['symbol']}")
    return failures + enforce_risk(artifact, artifact)


def enforce_risk(final: dict, risk: dict) -> list[str]:
    constraints = {row["symbol"]: row for row in risk["constraints"]}
    banned = {(veto["symbol"], action) for veto in risk["hard_vetoes"] for action in veto["blocked_actions"]}
    failures = []
    if risk.get("blocked") and any(row["action"] in ("BUY", "SELL") for row in final["decisions"]):
        failures.append("risk review blocked all orders in this cycle")
    for row in final["decisions"]:
        symbol, action = row["symbol"], row["action"]
        limit = constraints.get(symbol)
        if limit is None:
            failures.append(f"{symbol} has no accepted risk constraint")
            continue
        if action not in limit["allowed_actions"] or (symbol, action) in banned:
            failures.append(f"{symbol} {action} is outside the accepted risk actions or subject to a hard veto")
        if not limit["min_target_weight"] - _TOLERANCE <= row["target_weight"] <= limit["max_target_weight"] + _TOLERANCE:
            failures.append(f"{symbol} target_weight is outside the accepted risk bounds")
    return failures
