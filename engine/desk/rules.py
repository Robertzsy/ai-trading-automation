"""Desk rules: load, validate and version the declarative policy under ``engine/desk/rules``.

Everything that can be tuned lives in that directory (protocol, roles, artifacts,
gates, teams, prompts).  This module only loads it, proves the references close,
and hands out an immutable snapshot so an in-flight cycle never observes a
half-edited rule set.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List

import yaml

RULES_ROOT = Path(__file__).resolve().parent / "rules"


class RulesInvalid(ValueError):
    """The rules package is malformed or its references do not close."""


@dataclass(frozen=True)
class Rules:
    version: str
    desk: Dict[str, Any]
    policy: Dict[str, Any]
    roles: Dict[str, Dict[str, Any]]
    artifacts: Dict[str, Dict[str, Any]]
    gates: Dict[str, Dict[str, Any]]
    teams: Dict[str, Dict[str, Any]]
    prompts: Dict[str, str]
    root: Path

    def turn(self, turn_id: str) -> Dict[str, Any]:
        for item in self.desk.get("turns", []):
            if item.get("id") == turn_id:
                return item
        raise RulesInvalid(f"unknown turn: {turn_id}")

    def role(self, role_id: str) -> Dict[str, Any]:
        try:
            return self.roles[role_id]
        except KeyError as error:
            raise RulesInvalid(f"unknown role: {role_id}") from error

    def prompt(self, name: str) -> str:
        try:
            return self.prompts[name]
        except KeyError as error:
            raise RulesInvalid(f"unknown prompt: {name}") from error

    @property
    def turns(self) -> List[Dict[str, Any]]:
        return sorted(self.desk.get("turns", []), key=lambda item: int(item.get("index", 0)))

    @property
    def limits(self) -> Dict[str, Any]:
        return dict(self.policy.get("limits") or {})

    @property
    def agent_team(self) -> Dict[str, Any]:
        return dict(self.policy.get("agent_team") or {})


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise RulesInvalid(f"{path.name}: {error}") from error


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RulesInvalid(message)


def _as_dict(value: Any, where: str) -> Dict[str, Any]:
    _require(isinstance(value, dict), f"{where} must be an object")
    return dict(value)


def fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).replace("\\", "/").encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _validate(rules: Rules) -> None:
    _require(rules.desk.get("turns"), "desk.yaml: turns is required")
    indexes = set()
    for turn in rules.desk["turns"]:
        _require(bool(turn.get("id")), "desk.yaml: every turn needs an id")
        _require(isinstance(turn.get("index"), int), f"desk.yaml: turn {turn.get('id')} needs an integer index")
        _require(turn["index"] not in indexes, f"desk.yaml: duplicate turn index {turn['index']}")
        indexes.add(turn["index"])
        role = turn.get("role")
        _require(role in rules.roles, f"desk.yaml: turn {turn['id']} references unknown role {role}")
        prompt = turn.get("prompt")
        if prompt:
            _require(Path(prompt).stem in rules.prompts, f"desk.yaml: turn {turn['id']} references missing prompt {prompt}")
        artifact = turn.get("artifact")
        if artifact is not None:
            _require(artifact in rules.artifacts, f"desk.yaml: turn {turn['id']} references unknown artifact {artifact}")
        team = turn.get("team")
        if team is not None:
            _require(team in rules.teams, f"desk.yaml: turn {turn['id']} references unknown team {team}")
        for gate in turn.get("gates") or []:
            _require(gate in rules.gates, f"desk.yaml: turn {turn['id']} references unknown gate {gate}")
        children = turn.get("children") or []
        if isinstance(children, dict):
            group = children.get("group")
            if group:
                _require(any(role.get("group") == group for role in rules.roles.values()),
                         f"desk.yaml: turn {turn['id']} children group {group} has no roles")
        else:
            for child in children:
                _require((child or {}).get("role") in rules.roles,
                         f"desk.yaml: turn {turn['id']} references unknown child role")
    for name, team in rules.teams.items():
        for member in team.get("members") or []:
            _require(member in rules.roles, f"teams/{name}: unknown member {member}")
        for task in team.get("task_dag") or []:
            owner = (task or {}).get("owner")
            if owner and owner != "lead":
                _require(owner in rules.roles, f"teams/{name}: task owner {owner} is not a role")
            deliverable = (task or {}).get("deliverable")
            if deliverable:
                _require(deliverable in rules.artifacts, f"teams/{name}: unknown deliverable {deliverable}")
    for name, role in rules.roles.items():
        artifact = role.get("artifact")
        if artifact is not None:
            _require(artifact in rules.artifacts, f"roles/{name}: unknown artifact {artifact}")
    policy = rules.policy
    _require(isinstance(policy.get("tools"), dict), "policy.yaml: tools is required")
    for tool in policy["tools"].get("forbidden_everywhere") or []:
        _require(isinstance(tool, str), "policy.yaml: forbidden_everywhere must be strings")


def load_rules(root: Path | str | None = None) -> Rules:
    root = Path(root) if root else RULES_ROOT
    _require(root.is_dir(), f"desk rules directory missing: {root}")
    desk = _as_dict(_read_yaml(root / "desk.yaml"), "desk.yaml")
    policy = _as_dict(_read_yaml(root / "policy.yaml"), "policy.yaml")

    roles: Dict[str, Dict[str, Any]] = {}
    for path in sorted((root / "roles").glob("*.yaml")):
        role = _as_dict(_read_yaml(path), f"roles/{path.name}")
        role_id = role.get("id")
        _require(bool(role_id), f"roles/{path.name}: id is required")
        _require(role_id not in roles, f"roles/{path.name}: duplicated role id {role_id}")
        roles[role_id] = role

    artifacts: Dict[str, Dict[str, Any]] = {}
    for path in sorted((root / "artifacts").glob("*.json")):
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as error:
            raise RulesInvalid(f"artifacts/{path.name}: {error}") from error
        _require(isinstance(schema, dict) and schema.get("type") == "object",
                 f"artifacts/{path.name}: a JSON Schema object is required")
        artifacts[path.stem] = schema

    gates: Dict[str, Dict[str, Any]] = {}
    for path in sorted((root / "gates").glob("*.yaml")):
        gate = _as_dict(_read_yaml(path), f"gates/{path.name}")
        gate_id = gate.get("id") or path.stem
        _require(bool(gate.get("checks")), f"gates/{path.name}: checks are required")
        gates[gate_id] = gate

    teams: Dict[str, Dict[str, Any]] = {}
    for path in sorted((root / "teams").glob("*.yaml")):
        team = _as_dict(_read_yaml(path), f"teams/{path.name}")
        _require(bool(team.get("id")), f"teams/{path.name}: id is required")
        teams[team["id"]] = team

    prompts: Dict[str, str] = {}
    for path in sorted((root / "prompts").glob("*.md")):
        prompts[path.stem] = path.read_text(encoding="utf-8")

    rules = Rules(version=fingerprint(root), desk=desk, policy=policy, roles=roles,
                  artifacts=artifacts, gates=gates, teams=teams, prompts=prompts, root=root)
    _validate(rules)
    return rules


class RuleStore:
    """Hot-reloadable rule snapshot. In-flight cycles keep the snapshot they started with."""

    def __init__(self, root: Path | str | None = None, *, watch_seconds: float = 5.0):
        self.root = Path(root) if root else RULES_ROOT
        self.watch_seconds = float(watch_seconds)
        self._lock = threading.Lock()
        self._rules = load_rules(self.root)
        self._checked = time.monotonic()

    def current(self) -> Rules:
        with self._lock:
            if self.watch_seconds and time.monotonic() - self._checked >= self.watch_seconds:
                self._checked = time.monotonic()
                latest = fingerprint(self.root)
                if latest != self._rules.version:
                    self._rules = load_rules(self.root)
            return self._rules

    def reload(self) -> Rules:
        with self._lock:
            self._rules = load_rules(self.root)
            self._checked = time.monotonic()
            return self._rules

    def version(self) -> str:
        return self.current().version

    def snapshot(self) -> Rules:
        """A rules object whose version is frozen for the duration of one cycle."""
        return self.current()

    def sections(self, section: str = "all") -> Dict[str, Any]:
        rules = self.current()
        data = {
            "version": rules.version,
            "desk": rules.desk,
            "policy": rules.policy,
            "roles": rules.roles,
            "artifacts": rules.artifacts,
            "gates": rules.gates,
            "teams": rules.teams,
        }
        if section == "all":
            return data
        if section not in data:
            raise RulesInvalid(f"unknown rules section: {section}")
        return {"version": rules.version, section: data[section]}
