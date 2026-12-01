"""Append-only cycle event log: the audit trail, the UI feed and the recovery source."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from engine.atomic_write import write_text_atomic

from . import storage

EVENT_TYPES = (
    "cycle_start", "rules_loaded", "turn_start", "brief_issued", "subagent_spawned",
    "artifact_committed", "gate_result", "turn_end", "escalation", "cycle_end",
)


def _path(cycle_id: str) -> Path:
    return storage.cycle_dir(cycle_id) / "events.jsonl"


def append(cycle_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Append one event with a monotonic per-cycle sequence number."""
    rows = read(cycle_id)[0]
    seq = (rows[-1]["seq"] + 1) if rows else 1
    row = {"seq": seq, "cycle_id": storage.validate_cycle_id(cycle_id), **event}
    path = _path(cycle_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return row


def read(cycle_id: str, cursor: int = 0) -> Tuple[List[Dict[str, Any]], int]:
    path = _path(cycle_id)
    if not path.exists():
        return [], cursor
    rows: List[Dict[str, Any]] = []
    last = cursor
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if int(row.get("seq", 0)) <= cursor:
            continue
        rows.append(row)
        last = int(row.get("seq", last))
    return rows[:200], last


def fold(cycle_id: str) -> Dict[str, Any]:
    """Rebuild the recovery view: finished turns, committed artifacts and retries."""
    state: Dict[str, Any] = {"turns": {}, "artifacts": {}, "attempts": {}, "status": "unknown",
                             "rules_version": None, "seq": 0}
    for row in read(cycle_id)[0]:
        kind = row.get("type")
        state["seq"] = int(row.get("seq", state["seq"]))
        if row.get("rules_version"):
            state["rules_version"] = row["rules_version"]
        if kind == "cycle_start":
            state["status"] = "running"
        elif kind == "turn_start":
            state["turns"][row.get("turn")] = {"status": "active", "started_at": row.get("at")}
            state["attempts"][row.get("turn")] = int(state["attempts"].get(row.get("turn"), 0)) + 1
        elif kind == "artifact_committed":
            artifact = row.get("artifact") or {}
            state["artifacts"][artifact.get("name")] = artifact
        elif kind == "turn_end":
            state["turns"][row.get("turn")] = {"status": row.get("status", "done"),
                                               "finished_at": row.get("at")}
        elif kind == "escalation":
            state["status"] = "escalated"
            state["escalation"] = row.get("reason")
        elif kind == "cycle_end":
            state["status"] = row.get("status", "completed")
    return state


def write_snapshot(cycle_id: str, name: str, value: Dict[str, Any]) -> None:
    """Persist a derived snapshot (status/usage) for cheap UI polling."""
    path = storage.cycle_dir(cycle_id) / f"{name}.json"
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def read_snapshot(cycle_id: str, name: str) -> Optional[Dict[str, Any]]:
    return storage.read_json(storage.cycle_dir(cycle_id) / f"{name}.json", None)
