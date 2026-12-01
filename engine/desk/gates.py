"""Declarative gates: evaluate the checks in ``rules/gates/*.yaml`` against one artifact.

Expressions are authored in the local rules package (trusted, versioned files), so a
restricted ``eval`` with an explicit helper namespace is used instead of a hand-written
parser.  No builtins are exposed and every failure is reported, never raised into the
cycle.
"""
from __future__ import annotations

import datetime as _dt
import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from .artifacts import EvidenceRegistry
from .rules import Rules

_LAMBDA = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*->")
_LAMBDA2 = re.compile(r"\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*->")
_DAYS = re.compile(r"-\s*(\d+)d\b")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Day:
    """Small date wrapper so ``as_of < cycle.as_of - 3d`` reads naturally in YAML."""

    __slots__ = ("value",)

    def __init__(self, value: Any):
        self.value = _dt.date.fromisoformat(str(value)[:10])

    def _other(self, other: Any) -> Any:
        return other.value if isinstance(other, Day) else other

    def __lt__(self, other: Any) -> bool:
        return self.value < self._other(other)

    def __le__(self, other: Any) -> bool:
        return self.value <= self._other(other)

    def __gt__(self, other: Any) -> bool:
        return self.value > self._other(other)

    def __ge__(self, other: Any) -> bool:
        return self.value >= self._other(other)

    def __eq__(self, other: Any) -> bool:
        return self.value == self._other(other)

    def __sub__(self, other: Any) -> Any:
        if isinstance(other, Day):
            return (self.value - other.value).days
        return Day(self.value - _dt.timedelta(days=int(other)))

    def __str__(self) -> str:
        return self.value.isoformat()


class Attr(dict):
    """Dict with attribute access, recursive wrapping and ISO-date detection."""

    def __getattr__(self, name: str) -> Any:
        try:
            value = self[name]
        except KeyError as error:
            raise AttributeError(name) from error
        return wrap(value)

    def __getitem__(self, name: Any) -> Any:
        return wrap(super().__getitem__(name))


def wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return Attr({key: wrap(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return [wrap(item) for item in value]
    if isinstance(value, str) and _DATE.match(value[:10]):
        try:
            return Day(value)
        except ValueError:
            return value
    return value


DEFAULTS = {
    "facts": [], "risks": [], "gaps": [], "falsify_conditions": [], "evidence_ids": [],
    "decisions": [], "key_disagreements": [], "open_risks": [], "adjustments": [],
    "summary": "", "thesis": "", "verdict": "", "assessment": "", "stance": "",
}


def _view(payload: Any) -> "Attr":
    return wrap({**DEFAULTS, **(payload or {})})


class ArtifactsView(Attr):
    """Artifact map that answers with an empty view instead of raising for absent stages."""

    def __getattr__(self, name: str) -> Any:
        try:
            return super().__getattr__(name)
        except AttributeError:
            return _view({})

    def has(self, name: str) -> bool:
        try:
            return bool(dict.__getitem__(self, name))
        except KeyError:
            return False


@dataclass
class GateResult:
    id: str
    severity: str
    passed: bool
    message: str = ""
    gate: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "gate": self.gate, "severity": self.severity,
                "passed": self.passed, "message": self.message}


def _arity(predicate: Any) -> int:
    try:
        return len(inspect.signature(predicate).parameters)
    except (TypeError, ValueError):
        return 1


def _every(items: Iterable[Any], predicate) -> bool:
    if isinstance(items, dict):
        if not items:
            return True
        wants_pair = _arity(predicate) >= 2
        for key, value in items.items():
            passed = predicate(key, value) if wants_pair else predicate(key)
            if not passed:
                return False
        return True
    return all(bool(predicate(item)) for item in items)


def _exists(items: Iterable[Any], predicate: Any = None) -> bool:
    """Membership test when given a value, predicate test when given a callable."""
    if predicate is None:
        return any(True for _ in items)
    if callable(predicate):
        return any(bool(predicate(item)) for item in items)
    try:
        return predicate in items
    except TypeError:
        return any(predicate == item for item in items)


def _count(items: Iterable[Any]) -> int:
    if items is None:
        return 0
    try:
        return len(items)  # type: ignore[arg-type]
    except TypeError:
        return sum(1 for _ in items)


def _sum(items: Iterable[Any], selector=None) -> float:
    rows = list(items or [])
    if selector is None:
        return float(sum(rows))
    return float(sum(float(selector(row) or 0) for row in rows))


def _unique(items: Iterable[Any]) -> List[Any]:
    seen, rows = set(), []
    for item in items:
        key = str(item)
        if key not in seen:
            seen.add(key)
            rows.append(item)
    return rows


def _matches(text: Any, pattern: str) -> bool:
    try:
        return re.search(pattern, str(text or "")) is not None
    except re.error:
        return False


HELPERS = {"every": _every, "exists": _exists, "count": _count, "sum": _sum,
           "unique": _unique, "matches": _matches, "abs": abs, "len": len,
           "float": float, "int": int, "str": str, "all": all, "any": any,
           "min": min, "max": max, "set": set}


class RegistryView:
    def __init__(self, registry: EvidenceRegistry):
        self._registry = registry

    @property
    def ids(self) -> set:
        return self._registry.ids

    def by_category(self, ids: Iterable[str], category: str) -> int:
        return self._registry.by_category(list(ids or []), category)


def evaluate(expression: str, namespace: Dict[str, Any]) -> Any:
    text = _LAMBDA2.sub(r"lambda \1, \2:", str(expression))
    text = _LAMBDA.sub(r"lambda \1:", text)
    text = _DAYS.sub(r"- \1", text)
    scope = {"__builtins__": {}, **HELPERS, **namespace}
    return eval(text, scope)  # noqa: S307 - trusted local rules package
    # (No builtins; only the helper namespace above is visible.)


def _render(template: str, values: Dict[str, Any]) -> str:
    text = str(template or "")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def run(gate_names: Iterable[str], rules: Rules, *, artifact: Dict[str, Any], artifact_name: str,
        role_rule: Optional[Dict[str, Any]], cycle: Dict[str, Any],
        registry: EvidenceRegistry, artifacts: Optional[Dict[str, Any]] = None,
        calc: Any = None, price: Any = None, mandate: Optional[Dict[str, Any]] = None) -> List[GateResult]:
    results: List[GateResult] = []
    artifacts = artifacts or {}
    values = {
        "role": (role_rule or {}).get("id"),
        "count": len(artifact.get("evidence_ids") or []),
        "min": ((role_rule or {}).get("evidence_min") or {}).get("total"),
        "missing": "", "detail": "", "symbol": artifact.get("symbol"),
    }
    namespace = {
        "artifact": _view(artifact),
        "artifacts": ArtifactsView({name: _view(value) for name, value in artifacts.items()}),
        "role": wrap(role_rule or {}),
        "cycle": wrap(cycle),
        "mandate": wrap(mandate or {}),
        "registry": RegistryView(registry),
        "calc": calc,
        "price": price,
    }
    for gate_name in gate_names:
        gate = rules.gates.get(gate_name)
        if not gate:
            results.append(GateResult(id="unknown_gate", severity="block", passed=False,
                                      message=f"unknown gate: {gate_name}", gate=str(gate_name)))
            continue
        applies = gate.get("applies_to")
        if applies and artifact_name not in applies:
            continue
        severity = str(gate.get("severity") or "block")
        for check in gate.get("checks") or []:
            check_id = str((check or {}).get("id") or "check")
            only = (check or {}).get("applies_to")
            if only and artifact_name not in only:
                continue
            expression = str((check or {}).get("expr") or "")
            try:
                passed = bool(evaluate(expression, namespace))
                message = "" if passed else _render(str(check.get("message") or ""), values)
            except Exception as error:  # noqa: BLE001 - a broken rule must not crash a cycle
                passed = False
                message = f"规则表达式执行失败：{type(error).__name__}: {error}"
            results.append(GateResult(id=check_id, severity=severity, passed=passed,
                                      message=message, gate=str(gate_name)))
    return results


def blocking(results: Iterable[GateResult]) -> List[GateResult]:
    return [row for row in results if not row.passed and row.severity == "block"]
