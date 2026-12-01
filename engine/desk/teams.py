"""Team protocol helpers.

Debates and risk panels run on the DSH experimental Agent Teams surface
(``spawn_teammate`` / ``send_message`` / ``team_task_*``).  The engine does not spawn
them: the Lead does, inside its own warm session.  This module renders the exact team
instructions for the Lead prompt and keeps the deterministic checks around results.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List

from .rules import Rules


def compile_team(rules: Rules, team: Dict[str, Any]) -> Dict[str, Any]:
    skills = dict(team.get("member_skills") or {})
    members = []
    for role_id in team.get("members") or []:
        role = rules.roles[role_id]
        members.append({"id": role_id, "goal": role.get("goal"), "artifact": role.get("artifact"),
                        "skill": skills.get(role_id) or f"desk-{role_id.replace('_', '-')}",
                        "tools": role.get("tools") or []})
    tasks = []
    for task in team.get("task_dag") or []:
        tasks.append({"id": task.get("id"), "owner": task.get("owner"),
                      "deliverable": task.get("deliverable"),
                      "depends_on": list(task.get("depends_on") or [])})
    return {"id": team.get("id"), "members": members, "tasks": tasks,
            "member_skills": dict(team.get("member_skills") or {}),
            "member_prompt": team.get("member_prompt") or "",
            "rounds": int(team.get("rounds") or 1),
            "peer_messaging": bool(team.get("peer_messaging", True)),
            "spawn": dict(team.get("spawn") or {}),
            "focus_prompt": team.get("focus_prompt") or "",
            "termination": list(team.get("termination") or []),
            "synthesis": dict(team.get("synthesis") or {})}


def instructions(rules: Rules, team: Dict[str, Any], context: Dict[str, Any]) -> str:
    """Render the Agent Teams instruction block the Lead must follow."""
    compiled = compile_team(rules, team)
    spawn = compiled["spawn"]
    provider = spawn.get("provider") or "fork"
    lines: List[str] = [
        "## 团队机制（DSH experimental agent-team）",
        f"本轮团队：{compiled['id']}；成员：{'、'.join(member['id'] for member in compiled['members'])}。",
        f"1. 用 spawn_teammate 逐个建立成员，profile 必须是 `{provider}`"
        "（继承你这个会话已完成回合，保持缓存命中），name 用角色 id。",
        "2. 用 team_task_create 建立任务 DAG 并分配 owner：",
    ]
    for task in compiled["tasks"]:
        depends = f"（依赖 {', '.join(task['depends_on'])}）" if task["depends_on"] else ""
        lines.append(f"   - {task['id']} → owner={task['owner']}，交付 {task['deliverable']}{depends}")
    if compiled["peer_messaging"]:
        lines.append("3. 成员间需要追问时用 send_message 直接对话；回复必须引用已登记证据 id。")
    lines.append(f"4. 轮次上限 {compiled['rounds']}；终止条件：{'、'.join(compiled['termination'])}。")
    lines.append("5. 到时用 interrupt_agent 收尾；你只做协调与汇总，不替成员发言。")
    focus = compiled["focus_prompt"].strip()
    if focus:
        lines += ["", "本轮焦点模板：", focus]
    synthesis = compiled["synthesis"]
    if synthesis:
        lines += ["", f"6. 汇总由 {synthesis.get('by')} 完成，产出 {synthesis.get('artifact')}。"]
    return "\n".join(lines)


def independence(views: Iterable[Dict[str, Any]], overlap_max: float = 0.6) -> Dict[str, Any]:
    """Cheap independence check: shared tokens between members' key points."""
    texts = []
    for view in views or []:
        if not isinstance(view, dict):
            continue
        parts = [str(view.get("thesis") or ""), str(view.get("assessment") or "")]
        parts += [str(item) for item in view.get("points") or []]
        texts.append(" ".join(parts))
    if len(texts) < 2:
        return {"checked": False, "overlap": 0.0, "warning": False}

    def tokens(text: str) -> set:
        return {token for token in text.replace("\n", " ").split() if len(token) >= 2}

    pairs = []
    worst = 0.0
    for index, first in enumerate(texts):
        for second in texts[index + 1:]:
            a, b = tokens(first), tokens(second)
            if not a or not b:
                continue
            overlap = len(a & b) / min(len(a), len(b))
            worst = max(worst, overlap)
            pairs.append(round(overlap, 3))
    return {"checked": bool(pairs), "overlap": round(worst, 3),
            "overlap_max": overlap_max, "warning": worst > overlap_max, "pairs": pairs}
