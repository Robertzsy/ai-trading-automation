"""Deterministic, read-only statistics for the DSH portfolio research plugin."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import sys


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("需要数值，缺失数据不能按零处理")
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("无效数值")
    return result


def rounded(value, digits=2):
    return float(value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def amount(usd):
    if usd is None:
        return None
    # Always provide the exact source amount as well as the Chinese display unit.
    return {"USD": f"{usd:,f}", "亿美元": format(usd / Decimal(10**8), "f")}


def growth(current, prior):
    if current is None or prior is None:
        return {"pct": None, "status": "缺值"}
    if prior <= 0:
        status = "零基数" if prior == 0 else (
            "扭亏" if current > 0 else "盈亏平衡" if current == 0 else
            "亏损收窄" if current > prior else "亏损扩大" if current < prior else "亏损持平")
        return {"pct": None, "status": status}
    return {"pct": rounded((current - prior) * 100 / prior),
            "status": "转亏" if current < 0 else "增长" if current > prior else "下降" if current < prior else "持平"}


def financial_comparison(financials, cutoff):
    """Compare like-for-like disclosed USD quarters. Never splice parent and group earnings."""
    if financials.get("currency") != "USD" or not financials.get("records"):
        return {"status": "缺可比美元季报"}
    records = []
    for values in financials["records"]:
        row = dict(zip(financials["columns"], values, strict=True))
        end = date.fromisoformat(row["period_end"])
        if end <= date.fromisoformat(row["disclosed_at"]) < date.fromisoformat(cutoff):
            records.append((end, row))
    if not records:
        return {"status": "截至采集日无可用季报"}
    latest = max(d for d, _ in records)

    def unique(low, high):
        choices = [r for day, r in records if low <= (latest - day).days <= high]
        if len(choices) != 1:
            return None
        return choices[0]

    current = unique(0, 0)
    if current is None:
        return {"status": "最新季度有多个版本，需要复核"}
    profit = "net_income_parent" if current.get("net_income_parent") is not None else "net_income"

    def metric(row, key):
        return None if row.get(key) is None else number(row[key])

    def basis(row):
        return {"期末": row["period_end"], "披露": row["disclosed_at"],
                "营收": amount(metric(row, "revenue")), "利润": amount(metric(row, profit))}

    def compare(ref):
        if not ref:
            return {"status": "无唯一可比季度"}
        result = basis(ref)
        for label, key in (("营收变动", "revenue"), ("利润变动", profit), ("基本EPS变动", "eps_basic")):
            result[label] = growth(metric(current, key), metric(ref, key))
        now, old = metric(current, "gross_margin_pct"), metric(ref, "gross_margin_pct")
        result["毛利率变动_百分点"] = rounded(now - old) if None not in (now, old) else None
        return result

    return {"利润口径": "归母净利润" if profit == "net_income_parent" else "净利润",
            "变动单位": "营收、利润与基本EPS的pct表示相对增速%，毛利率之差才用百分点",
            "本季": basis(current), "同比": compare(unique(350, 380)), "环比": compare(unique(75, 105))}


def portfolio(snapshot, profile, targets):
    """Weights are absolute percent of equity, with no assumed fills, slippage or new prices."""
    if profile not in ("aggressive", "neutral", "conservative"):
        raise ValueError("未知策略档位")
    limits = snapshot["limits"][profile]
    quotes = {q["symbol"]: q for q in snapshot["quotes"]}
    cash, equity = number(snapshot["cash"]), number(snapshot["equity"])
    if equity <= 0:
        raise ValueError("权益无效")
    values = {}
    for code, lot in snapshot["holdings"].items():
        q = quotes.get(code)
        if not q or number(q["price"]) != number(lot["price"]) or number(q["price"]) <= 0:
            raise ValueError("持仓与行情快照不一致")
        values[code] = number(lot["shares"]) * number(q["price"])
    if abs(cash + sum(values.values()) - equity) > Decimal("0.01"):
        raise ValueError("市值加现金与权益不一致")
    current = {k: v * 100 / equity for k, v in values.items()}
    after = current.copy()
    changed = {}
    if not isinstance(targets, str) or len(targets) > 512:
        raise ValueError("目标格式不正确")
    if targets.strip():
        for pair in targets.upper().replace("，", ",").split(","):
            match = re.fullmatch(r"([A-Z]{1,6}(?:[.][A-Z])?)\s*=\s*(\d{1,3}(?:[.]\d{1,4})?)%?", pair.strip())
            if not match:
                raise ValueError("目标应为 代码=目标总仓位百分数")
            code, raw = match.groups()
            target = Decimal(raw)
            if code not in quotes or target > 100 or code in changed:
                raise ValueError("代码缺少报价、重复或仓位超出 0–100")
            after[code] = target
            changed[code] = target - current.get(code, Decimal(0))

    def sectors(weights):
        totals = defaultdict(Decimal)
        for code, value in weights.items():
            if value:
                totals[quotes[code].get("sector") or "未知"] += value
        return totals

    before_sector, after_sector = sectors(current), sectors(after)
    def constituents(weights, key):
        return sorted(code for code, weight in weights.items()
                      if weight and (quotes[code].get("sector") or "未知") == key)
    sector_cap = number(snapshot["single_sector_max_pct"])
    turnover = sum(map(abs, changed.values()), Decimal(0))
    checks = []
    for code, delta in changed.items():
        if delta > 0 and after[code] > number(limits["max_position_pct"]):
            checks.append(f"{code} 增仓超单股上限")
        if abs(delta) > number(limits["max_order_value_pct"]):
            checks.append(f"{code} 单次调整超单笔上限")
    for sector, value in after_sector.items():
        if sector == "未知":
            checks.append("存在未分类标的，无法完整核对行业限额")
        elif value > sector_cap:
            checks.append(f"{sector} 超行业上限")
    total = sum(after.values(), Decimal(0))
    if total > number(limits["max_total_position_pct"]) or 100 - total < number(limits["min_cash_reserve_pct"]):
        checks.append("总仓位或现金留存不符")
    if turnover > number(limits["max_cycle_turnover_pct"]):
        checks.append("超单轮换手上限")
    if len([v for v in changed.values() if v]) > limits["max_orders_per_cycle"]:
        checks.append("超单轮操作数")

    def action(code):
        delta = changed.get(code, 0)
        if delta > 0:
            return "加仓" if current.get(code) else "新建"
        if delta < 0:
            return "减仓" if after[code] else "清仓"
        return "维持"

    return {"profile": profile, "as_of": snapshot["as_of"], "current_pct": rounded(sum(current.values(), Decimal(0))),
            "target_pct": rounded(total), "cash_after_pct": rounded(100 - total),
            "change_pp": rounded(sum(changed.values(), Decimal(0))), "turnover_pct": rounded(turnover),
            "positions": {code: {"action": action(code), "current_pct": rounded(current.get(code, Decimal(0))),
                                 "target_pct": rounded(v, 4), "change_pp": rounded(changed.get(code, Decimal(0)), 4),
                                 "change_usd": rounded(changed.get(code, Decimal(0)) * equity / 100)}
                          for code, v in after.items()},
            "sector_pct": {k: {"current": rounded(before_sector[k]), "target": rounded(after_sector[k]),
                               "current_symbols": constituents(current, k), "target_symbols": constituents(after, k),
                               "remaining_pp": rounded(sector_cap - after_sector[k]) if k != "未知" else None}
                           for k in sorted(before_sector.keys() | after_sector.keys())},
            "above_single_limit": [k for k, v in after.items() if v > number(limits["max_position_pct"])],
            "warnings": checks}


if __name__ == "__main__":
    request = json.load(sys.stdin, parse_float=Decimal)
    try:
        if request["kind"] == "quarter":
            result = financial_comparison(request["financials"], request["cutoff"])
        elif request["kind"] == "weights":
            result = portfolio(request["snapshot"], request["profile"], request["targets"])
        else:
            raise ValueError("不支持的计算")
    except (ValueError, ArithmeticError, KeyError, TypeError):
        result = {"error": "数据或格式无效，检查是否缺失、重复、单位不符或目标不在范围内"}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
