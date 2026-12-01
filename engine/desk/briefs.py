"""Brief rendering: the six-element contract the Lead must satisfy for every child."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")


def _lookup(context: Dict[str, Any], path: str) -> Any:
    value: Any = context
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def render(template: str, context: Dict[str, Any]) -> str:
    def replace(match: re.Match) -> str:
        value = _lookup(context, match.group(1))
        if value is None:
            return match.group(0)
        if isinstance(value, (list, tuple)):
            return "、".join(str(item) for item in value)
        if isinstance(value, dict):
            return ", ".join(f"{key}={value}" for key, value in value.items())
        return str(value)
    return _PLACEHOLDER.sub(replace, str(template or ""))


REQUIRED_ELEMENTS = ("目标", "输入", "必交工件", "质量要求", "预算", "禁止")


def child_brief(role_rule: Dict[str, Any], cycle: Dict[str, Any], *,
                evidence_ids: Iterable[str] | None = None, extra: str = "", focus: Iterable[str] = ()) -> str:
    """Render the six-element brief for one child role."""
    role_id = role_rule.get("id")
    minimum = role_rule.get("evidence_min") or {}
    quality = "引用能支持判断的证据 ID。说明影响判断的反证、数据缺口和量化口径。"
    if minimum.get("total"):
        quality += f"证据至少 {minimum['total']} 条。"
    if minimum.get("categories"):
        quality += f"分类下限 {minimum['categories']}。"
    lines: List[str] = [
        f"你是本轮分析台的执行角色 {role_id}。",
        "",
        f"目标：{role_rule.get('goal')}",
        "输入：引用任务资料中的证据 id，必要时按 id 读取原始材料。" if evidence_ids is None else
        "输入：本轮共享证据已加载在你的上下文里。允许引用的证据 id："
        + ("、".join(evidence_ids) if evidence_ids else "（无，先用工具取证并登记）"),
        f"必交工件：{role_rule.get('artifact')}（字段以 desk_submit_artifact 的校验结果为准）",
        "质量要求：" + quality,
        f"预算：最多补查 {role_rule.get('search_budget', 0)} 次；输出约 "
        f"{(role_rule.get('output_hint') or {}).get('max_words', 800)} 字以内。",
        f"禁止：{'、'.join(role_rule.get('forbidden') or ['提交决策', '再派子代理', '改文件'])}。",
    ]
    if role_rule.get("notes"):
        lines += ["", f"补充：{role_rule['notes']}"]
    if focus:
        lines += ["", "本轮重点："] + [f"- {item}" for item in focus]
    if extra:
        lines += ["", extra]
    lines += ["", "完成后必须调用 desk_submit_artifact 提交工件；不要返回自由文本结论。"]
    text = "\n".join(lines)
    missing = [element for element in REQUIRED_ELEMENTS if element not in text]
    if missing:
        raise ValueError(f"brief for {role_id} is missing elements: {missing}")
    return text


def validate_plan_briefs(plan: Dict[str, Any]) -> List[str]:
    """Check a cycle_plan's briefs carry the six required elements; returns problems."""
    problems: List[str] = []
    for index, brief in enumerate(plan.get("briefs") or []):
        text = brief if isinstance(brief, str) else str(brief)
        missing = [element for element in REQUIRED_ELEMENTS if element not in text]
        if missing:
            problems.append(f"brief[{index}] 缺少 {missing}")
    return problems
