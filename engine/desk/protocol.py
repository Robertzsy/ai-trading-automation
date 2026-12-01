"""Turn protocol: turn the declarative ``desk.yaml`` into an ordered execution plan."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .rules import Rules, RulesInvalid


@dataclass(frozen=True)
class ChildSpec:
    role: str
    group: Optional[str] = None
    parallel: bool = True
    conditional: Optional[str] = None
    max_followups: int = 2


@dataclass(frozen=True)
class Turn:
    id: str
    index: int
    role: str
    prompt: str
    artifact: Optional[str]
    team: Optional[str]
    gates: List[str] = field(default_factory=list)
    children: List[ChildSpec] = field(default_factory=list)
    submit_roles: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "index": self.index, "role": self.role, "prompt": self.prompt,
            "artifact": self.artifact, "team": self.team, "gates": list(self.gates),
            "children": [child.__dict__ for child in self.children],
            "submit_roles": list(self.submit_roles),
        }

    @property
    def canonical_role(self) -> str:
        return self.submit_roles[0] if self.submit_roles else self.role


def _children(raw: Any, rules: Rules) -> List[ChildSpec]:
    if not raw:
        return []
    if isinstance(raw, dict):
        group = raw.get("group")
        if not group:
            role = raw.get("role")
            if not role:
                return []
            return [ChildSpec(role=role, parallel=bool(raw.get("parallel", True)),
                              conditional=raw.get("conditional"),
                              max_followups=int(raw.get("max_followups", 2) or 0))]
        members = [role["id"] for role in rules.roles.values() if role.get("group") == group]
        if not members:
            raise RulesInvalid(f"children group {group} has no roles")
        return [ChildSpec(role=member, group=group, parallel=bool(raw.get("parallel", True)),
                          conditional=raw.get("conditional"),
                          max_followups=int(raw.get("max_followups", 2) or 0)) for member in members]
    specs = []
    for item in raw:
        role = (item or {}).get("role")
        if role not in rules.roles:
            raise RulesInvalid(f"unknown child role: {role}")
        specs.append(ChildSpec(role=role, parallel=bool(item.get("parallel", True)),
                               conditional=item.get("conditional"),
                               max_followups=int(item.get("max_followups", 2) or 0)))
    return specs


def resolve(rules: Rules) -> List[Turn]:
    """Resolve and validate the ordered turn list of one cycle."""
    turns: List[Turn] = []
    seen = set()
    for raw in rules.turns:
        turn_id = str(raw["id"])
        if turn_id in seen:
            raise RulesInvalid(f"duplicate turn id: {turn_id}")
        seen.add(turn_id)
        prompt_path = raw.get("prompt")
        prompt_name = prompt_path.rsplit("/", 1)[-1].rsplit(".", 1)[0] if prompt_path else "plan"
        if prompt_name not in rules.prompts:
            raise RulesInvalid(f"turn {turn_id}: prompt {prompt_name} is missing")
        turns.append(Turn(
            id=turn_id,
            index=int(raw["index"]),
            role=str(raw["role"]),
            prompt=prompt_name,
            artifact=raw.get("artifact"),
            team=raw.get("team"),
            gates=[str(gate) for gate in raw.get("gates") or []],
            children=_children(raw.get("children"), rules),
            submit_roles=[str(item) for item in raw.get("submit_roles") or []],
        ))
    turns.sort(key=lambda turn: turn.index)
    if not turns:
        raise RulesInvalid("desk.yaml has no turns")
    return turns


def team_for(rules: Rules, turn: Turn) -> Dict[str, Any]:
    if not turn.team:
        raise RulesInvalid(f"turn {turn.id} has no team")
    return rules.teams[turn.team]


def artefact_turns(rules: Rules) -> List[Turn]:
    return [turn for turn in resolve(rules) if turn.artifact]


def task_spec(turn, role, name, *, symbol=None, round_number=0, revision=0, dependencies=(), question=""):
    """A logical deliverable. Retries change the attempt, never this identity."""
    task_id = ":".join((turn, symbol or "_", role, name, str(round_number), str(revision)))
    return {
        "id": task_id, "turn": turn, "role": role, "name": name, "symbol": symbol,
        "round": round_number, "revision": revision, "dependencies": list(dependencies),
        "question": question,
    }


def compile_tasks(rules: Rules, symbols: List[str], *, serial_lead=False) -> List[dict]:
    """Materialize the required work and dependencies before model dispatch."""
    turns = {turn.id: turn for turn in resolve(rules)}
    tasks = []

    def add(turn, *, symbol=None, role=None, name=None, round_number=0, dependencies=()):
        stage = turns[turn]
        role = role or stage.canonical_role
        task = task_spec(turn, role, name or stage.artifact or rules.role(role)["artifact"],
                         symbol=symbol, round_number=round_number, dependencies=dependencies)
        tasks.append(task)
        return task["id"]

    plan = add("plan")
    trades = []
    verdicts = []
    debate = team_for(rules, turns["debate"])
    for symbol in symbols:
        if serial_lead:
            research = [add("research", role="lead", name="research_note", symbol=symbol, dependencies=[plan])]
        else:
            research = [add("research", role=child.role, symbol=symbol, dependencies=[plan])
                        for child in turns["research"].children]
        review = add("review", symbol=symbol, dependencies=research)
        prior = [review, *research]
        all_rounds = []
        rounds = 0 if serial_lead else int(debate["rounds"])
        for round_number in range(1, rounds + 1):
            pair = [add("debate", symbol=symbol, role=role, name=rules.role(role)["artifact"],
                        round_number=round_number, dependencies=prior)
                    for role in debate["members"]]
            all_rounds.extend(pair)
            prior = [*pair, review, *research]
        verdict = add("debate", symbol=symbol, dependencies=[review, *research, *all_rounds])
        verdicts.append(verdict)
        trades.append(add("trade", symbol=symbol, dependencies=[verdict]))
    portfolio = add("portfolio", dependencies=trades)
    views = [
        add("risk", role=role, name=rules.role(role)["artifact"], dependencies=[portfolio, *trades])
        for role in team_for(rules, turns["risk"])["members"]
        if not serial_lead and role != turns["risk"].canonical_role
    ]
    risk = add("risk", dependencies=[portfolio, *views, *trades])
    add("final", dependencies=[risk, portfolio, *trades, *verdicts])
    return tasks
