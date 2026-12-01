"""Price calculation and optional buy limit shared by order sizing and paper fills."""
from __future__ import annotations

import math
from typing import Any, Mapping


def paper_fill_price(reference: float, side: str, trading: Mapping[str, Any]) -> float:
    slippage = float(trading.get("slippage", 0) or 0)
    decimals = int(trading.get("price_decimals", 2) or 2)
    return round(reference * (1 + slippage if side == "BUY" else 1 - slippage), decimals)


def normalize_buy_limit(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            price = float(value)
        except OverflowError:
            pass
        else:
            if 0 < price < math.inf:
                return price
    raise ValueError("max_buy_price 必须是有限正数")


def buy_limit_rejection(value: Any, fill_price: float) -> dict | None:
    try:
        limit = normalize_buy_limit(value)
    except ValueError as error:
        return {"reason": str(error)}
    if fill_price > limit:
        return {"reason": f"试算成交价 {fill_price:g} 超过买入限价 {limit:g}",
                "reason_code": "BUY_PRICE_LIMIT_EXCEEDED", "estimated_fill_price": fill_price,
                "max_buy_price": limit}
    return None
