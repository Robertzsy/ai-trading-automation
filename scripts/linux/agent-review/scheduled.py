"""One scheduled DSH decision. No order tool or submission capability in this worker."""
import json
import math
import os
import sys
import uuid
from pathlib import Path

from collect import collect
from measurements import portfolio
from review import brief, check_current, delivery, dump, host, numeric_reference, turn

TASK = """你接管美股纸面账户本轮投资决策。以激进档为基准主动寻找值得承担的风险，独立判断资金用途。
如当前是中立或保守档，从同一组判断按当前风险预算调整入场节奏、仓位与保护。只输出当前档位一个方案。
全池自主选股，按需要调用 company_data，核对现有持仓和拟交易公司。行情表涨跌只表示当日变化。
主动比较机会和现金，允许不交易。缺少部分资料时评估重要性，合理调整仓位和置信度，标明未知。
优先用工具返回的数值，不要复述大段统计表。每个买卖决定仅指本轮立刻采取的动作，按先后顺序排列。
等待触发的机会用 WATCH，现有持仓无即时操作用 HOLD。涨价导致已有持仓超限时允许维持或减仓。
按当前账户和本批目标调用 portfolio_weights 复核总仓位、行业和现金。不要把尚未成交的卖出当作可用现金。
"""

FORMAT = """只返回一个 JSON 对象，无 Markdown、无额外字段。格式如下，尖括号内容换成真实结论。
{"summary":"<本轮组合判断、主动选择与取舍>","decisions":[{"symbol":"<代码>","action":"<BUY、SELL、HOLD、WATCH 之一>","target_pct":null,"confidence":0.0,"max_buy_price":null,"downside_stop":null,"reason":"<事实依据、判断和不确定性>","invalidation":"<失效或复核条件>"}]}
每个持仓必须有且只有一项。新标的至多 8 只，均须在本轮行情内。买入前查公司资料，选行业已知股票。
confidence 是 0 到 1 之间的真实置信度。BUY 和 SELL 填目标总仓位百分数 target_pct，3 代表 3%，清仓填 0。
BUY 必须填写含滑点可接受的最高买价 max_buy_price 和低于现价的失效价 downside_stop，均为正数美元。
SELL 只用于减仓或清仓，两项价格为 null。HOLD、WATCH 的目标和价格都为 null。未持仓才用 WATCH。
不设买卖配额。只在空仓且未找到值得关注的公司时允许 decisions 为空。"""


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("重复 JSON 字段")
        obj[key] = value
    return obj


def number(value, name):
    if type(value) not in (int, float) or not -1e12 < value < 1e12 or not math.isfinite(value):
        raise ValueError(f"{name} 必须是有效数字")
    return value


def clean(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"结论和依据须为非空文本，单项不超过 {limit} 字")
    return value.strip()


def parse(answer, data, facts):
    raw = answer.strip()
    if raw.startswith(("\x60\x60\x60json\n", "\x60\x60\x60\n")) and raw.endswith("\x60\x60\x60"):
        raw = raw.split("\n", 1)[1][:-3].strip()
    plan = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(plan, dict) or set(plan) != {"summary", "decisions"} or not isinstance(plan["decisions"], list):
        raise ValueError("缺少 summary 或 decisions，或包含多余字段")
    summary = clean(plan["summary"], 2400)
    quotes = {q["symbol"]: q for q in data["quotes"]}
    held = data["holdings"]
    seen, decisions, targets = set(), [], []
    for row in plan["decisions"]:
        if not isinstance(row, dict) or set(row) != {
            "symbol", "action", "target_pct", "confidence", "max_buy_price", "downside_stop", "reason", "invalidation"
        }:
            raise ValueError("逐股字段缺失或存在额外字段")
        symbol, action = clean(row["symbol"], 10).upper(), clean(row["action"], 8).upper()
        if symbol not in quotes or symbol in seen:
            raise ValueError(f"{symbol} 不在行情表中或重复")
        seen.add(symbol)
        if action not in (("BUY", "SELL", "HOLD") if symbol in held else ("BUY", "WATCH")):
            raise ValueError(f"{symbol} 动作与持仓不符")
        confidence = number(row["confidence"], "confidence")
        if not 0 <= confidence <= 1:
            raise ValueError("confidence 须在 0 至 1 之间")
        target, limit, stop = row["target_pct"], row["max_buy_price"], row["downside_stop"]
        quote = quotes[symbol]
        current = held.get(symbol, {}).get("shares", 0) * quote["price"] / data["equity"] * 100
        if action in ("BUY", "SELL"):
            target = number(target, "target_pct")
            if not 0 <= target <= 100 or round(target, 4) != target or (
                    target <= current if action == "BUY" else target >= current):
                raise ValueError(f"{symbol} 目标与方向不符，百分数最多四位小数")
            targets.append(f"{symbol}={target:.4f}")
        elif target is not None:
            raise ValueError(f"{symbol} 未调仓须将目标设为 null")
        decision = dict(symbol=symbol, action=action, confidence=confidence,
                        target_weight=(current if target is None else target) / 100,
                        reason=clean(row["reason"], 500), invalidation=clean(row["invalidation"], 400))
        if action == "BUY":
            if not 0 < number(stop, "downside_stop") < min(quote["price"], number(limit, "max_buy_price")):
                raise ValueError(f"{symbol} 失效价须低于现价与买价上限")
            if target > data["limits"][data["profile"]]["max_position_pct"]:
                raise ValueError(f"{symbol} 增仓超过单股上限")
            if symbol not in facts:
                raise ValueError(f"{symbol} 尚未查公司数据")
            decision.update(max_buy_price=limit, downside_stop=stop)
        elif limit is not None or stop is not None:
            raise ValueError(f"{symbol} 非买入决策的买价和失效价须为 null")
        decisions.append(decision)
    if set(held) - seen or len(seen - set(held)) > 8:
        raise ValueError("必须覆盖全部持仓，最多另选八只")
    allocation = portfolio(data, data["profile"], ",".join(targets))
    return dict(summary=summary, decisions=decisions, allocation=allocation)


def read_facts(folder):
    path = folder / "facts.jsonl"
    return {r["symbol"]: r for r in map(json.loads, path.read_text().splitlines())} if path.exists() else {}


def research(out, language, submit):
    data = collect(out, scheduled=True)
    check_current(data)
    mode = ("本轮经引擎复核后可自动进行纸面撮合。" if data["in_session"] and submit
            else "本轮只记录研究，休市或未启用执行时不会撮合、不会延后执行。")
    prompt = "\n".join([brief(data, TASK), delivery(data), "本轮策略档位 " + data["profile"], mode, FORMAT])
    if language == "en":
        prompt += "\nWrite all prose values in English. Keep the JSON field names and symbols unchanged."
    sandbox = out / "decision"
    sandbox.mkdir(mode=0o700)
    session = uuid.uuid4().hex
    with host(sandbox, out / "snapshot.json", "manager") as proc:
        for attempt in ("initial", "correction"):
            answer = turn(proc, session, sandbox, attempt, prompt)
            try:
                plan = parse(answer, data, read_facts(sandbox))
                break
            except ValueError as exc:
                if attempt == "correction":
                    raise
                prompt = f"结构校验未通过，原因是 {exc}。沿用本轮证据，仅修正不符合约定的内容。不要为通过校验编造数据或交易。\n" + FORMAT
    # Even a decision that became stale during research belongs in the report.
    # The parent rechecks prices, the actual account and mandate before submission.
    try:
        check_current(data)
    except (OSError, ValueError, RuntimeError, KeyError):
        plan["research_only"] = "研究期间账户、授权、行情时效或交易时段发生变化，或无法复核。保留研究，不提交。"
    lines = ["# 美股组合研究", "", plan["summary"], "", "## 操作顺序与复核条件", ""]
    for d in plan["decisions"]:
        detail = d["symbol"] + " · " + d["action"]
        if d["action"] in ("BUY", "SELL"):
            detail += f' · 目标 {100*d["target_weight"]:.4f}%'
        if d["action"] == "BUY":
            detail += f' · 买价上限 ${d["max_buy_price"]:g} · 失效价 ${d["downside_stop"]:g}'
        lines.extend([f'**{detail}**', d["reason"], "复核条件　" + d["invalidation"], ""])
    lines.append(numeric_reference(sandbox, [plan["allocation"]], scheduled=True))
    (out / "analysis.md").write_text("\n".join(lines))
    (out / "plan.json").write_text(dump(plan))
    print("Validated decisions", len(plan["decisions"]), flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    research(Path(sys.argv[1]).resolve(strict=True), sys.argv[2], sys.argv[3] == "paper")
