"""Artifact validation: JSON Schema first, then the semantic hooks that matter for research."""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional


from .rules import Rules
from .schema import validate as validate_schema


@dataclass
class Report:
    ok: bool = True
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)

    def add(self, code: str, message: str, *, path: str = "", severity: str = "error") -> None:
        row = {"code": code, "message": message, "path": path}
        if severity == "error":
            self.ok = False
            self.errors.append(row)
        else:
            self.warnings.append(row)

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "errors": self.errors, "warnings": self.warnings}


class EvidenceRegistry:
    """In-memory evidence registry for one cycle: ids, metadata and categories."""

    def __init__(self, rows: Optional[Iterable[Dict[str, Any]]] = None):
        self._rows: Dict[str, Dict[str, Any]] = {}
        for row in rows or []:
            self.add(row)

    def add(self, row: Dict[str, Any]) -> Dict[str, Any]:
        evidence_id = str(row.get("id") or "").strip()
        if not evidence_id:
            raise ValueError("evidence id is required")
        normalised = {
            "id": evidence_id,
            "title": str(row.get("title") or "")[:300],
            "source": str(row.get("source") or "")[:500],
            "claim": str(row.get("claim") or "")[:2000],
            "as_of": str(row.get("as_of") or "")[:40],
            "category": str(row.get("category") or "")[:60],
            "url": str(row.get("url") or "")[:500],
            "cycle_id": row.get("cycle_id"),
            "symbol": row.get("symbol"),
            "kind": row.get("kind") or "snapshot",
            "source_ids": list(row.get("source_ids") or []),
            "published_at": row.get("published_at"),
            "retrieved_at": row.get("retrieved_at"),
        }
        self._rows[evidence_id] = normalised
        return normalised

    @property
    def ids(self) -> set:
        return set(self._rows)

    def rows(self) -> List[Dict[str, Any]]:
        return list(self._rows.values())

    def get(self, evidence_id: str) -> Optional[Dict[str, Any]]:
        return self._rows.get(evidence_id)

    def by_category(self, evidence_ids: Iterable[str], category: str) -> int:
        return sum(1 for evidence_id in evidence_ids
                   if (self._rows.get(evidence_id) or {}).get("category") == category)


def _parse_date(value: Any) -> Optional[_dt.date]:
    text = str(value or "").strip()[:10]
    try:
        return _dt.date.fromisoformat(text)
    except ValueError:
        return None


def validate(name: str, artifact: Dict[str, Any], rules: Rules, *, cycle: Dict[str, Any],
             role_rule: Optional[Dict[str, Any]] = None, registry: Optional[EvidenceRegistry] = None,
             calc: Any = None, extra_ids: Optional[Iterable[str]] = None) -> Report:
    report = Report()
    schema = rules.artifacts.get(name)
    if schema is None:
        report.add("unknown_artifact", f"unknown artifact: {name}")
        return report
    if not isinstance(artifact, dict):
        report.add("not_object", "artifact must be a JSON object")
        return report
    for error in validate_schema(artifact, schema):
        report.add("schema", error["message"], path=error["path"])
    if not report.ok:
        return report

    registry = registry or EvidenceRegistry()
    ids = list(artifact.get("evidence_ids") or [])
    allowed = set(registry.ids) | set(extra_ids or [])

    # 1. every cited id must exist
    missing = [evidence_id for evidence_id in ids if evidence_id not in allowed]
    if missing:
        report.add("evidence_ids_registered", "引用了未登记的证据 id：" + ", ".join(missing[:20]))

    # 2. role evidence minimum
    if role_rule:
        minimum = role_rule.get("evidence_min") or {}
        total = int(minimum.get("total") or 0)
        if total and len(ids) < total:
            report.add("evidence_minimum", f"{role_rule.get('id')} 证据不足（{len(ids)}/{total}）")
        for category, count in (minimum.get("categories") or {}).items():
            actual = registry.by_category(ids, category)
            if actual < int(count or 0):
                report.add("category_minimum",
                           f"{role_rule.get('id')} 覆盖类别不足：{category} {actual}/{count}")

    # 3. no duplicate ids
    if len(ids) != len(set(ids)):
        report.add("evidence_duplicate", "证据 id 重复")

    # 4. as_of must not be in the future relative to the cycle
    cycle_as_of = _parse_date(cycle.get("as_of"))
    artifact_as_of = _parse_date(artifact.get("as_of"))
    if cycle_as_of and artifact_as_of and artifact_as_of > cycle_as_of:
        report.add("as_of_future", "工件 as_of 晚于本轮数据截止")
    for index, fact in enumerate(artifact.get("facts") or []):
        fact_date = _parse_date((fact or {}).get("as_of"))
        if cycle_as_of and fact_date and fact_date > cycle_as_of:
            report.add("fact_future", "引用了尚未发生的数据", path=f"facts/{index}/as_of")
        if (fact or {}).get("evidence_id") not in ids:
            report.add("fact_evidence", "事实必须引用本工件列出的证据 id", path=f"facts/{index}/evidence_id")

    # 5. derived values must match the deterministic calculator when supplied
    if calc is not None:
        for index, fact in enumerate(artifact.get("facts") or []):
            if str((fact or {}).get("source") or "") != "calc":
                continue
            if not calc.contains((fact or {}).get("value"), (fact or {}).get("window")):
                report.add("numeric_calc", "派生数值与程序计算不一致", path=f"facts/{index}/value")

    # 6. gaps must be disclosed in the summary
    gaps = artifact.get("gaps") or []
    summary = str(artifact.get("summary") or "")
    if gaps and not any(token in summary for token in ("缺口", "未提供", "无法核验")):
        report.add("gaps_undisclosed", "存在数据缺口但未在结论中说明", severity="warning")

    return report
