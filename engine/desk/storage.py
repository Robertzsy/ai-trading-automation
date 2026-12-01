"""Desk storage: atomic state, artifacts, briefs and usage under ``runtime/desk``."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from engine.atomic_write import write_text_atomic
from engine.paths import runtime_dir

_CYCLE = re.compile(r"^cyc-[0-9a-z-]{1,80}$")
_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def desk_root() -> Path:
    return runtime_dir() / "desk"


def home_dir() -> Path:
    return desk_root() / "home"


def cycles_dir() -> Path:
    return desk_root() / "cycles"


def sessions_path() -> Path:
    return desk_root() / "sessions.json"


def validate_cycle_id(cycle_id: str) -> str:
    text = str(cycle_id or "").strip()
    if not _CYCLE.match(text):
        raise ValueError("invalid cycle_id")
    return text


def validate_name(name: str, what: str = "name") -> str:
    text = str(name or "").strip()
    if not _SAFE.match(text):
        raise ValueError(f"invalid {what}")
    return text


def current_dir() -> Path:
    return desk_root() / "current"


def write_current(name: str, payload: Dict[str, Any]) -> Path:
    path = current_dir() / validate_name(name, "current file")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, payload)
    return path


def cycle_dir(cycle_id: str) -> Path:
    return cycles_dir() / validate_cycle_id(cycle_id)


def ensure_cycle(cycle_id: str) -> Path:
    directory = cycle_dir(cycle_id)
    for name in ("artifacts", "briefs", "events"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    return directory


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def state_path(cycle_id: str) -> Path:
    return cycle_dir(cycle_id) / "state.json"


def load_state(cycle_id: str) -> Optional[Dict[str, Any]]:
    return read_json(state_path(cycle_id))


def save_state(cycle_id: str, state: Dict[str, Any]) -> None:
    ensure_cycle(cycle_id)
    write_json(state_path(cycle_id), state)


def artifact_path(cycle_id: str, turn: str, name: str, role: str = "") -> Path:
    stem = f"{validate_name(turn, 'turn')}-{validate_name(name)}"
    if role:
        stem = f"{validate_name(turn, 'turn')}-{validate_name(role, 'role')}-{validate_name(name)}"
    return cycle_dir(cycle_id) / "artifacts" / f"{stem}.json"


def save_artifact(cycle_id: str, turn: str, name: str, artifact: Dict[str, Any], role: str = "") -> Path:
    path = artifact_path(cycle_id, turn, name, role)
    write_json(path, {"turn": turn, "name": name, "role": role or artifact.get("role"),
                      "saved_at": time.time(), "artifact": artifact})
    return path


def list_artifacts(cycle_id: str) -> List[Dict[str, Any]]:
    directory = cycle_dir(cycle_id) / "artifacts"
    if not directory.exists():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        payload = read_json(path, {}) or {}
        rows.append({"file": path.name, "turn": payload.get("turn"), "name": payload.get("name"),
                     "saved_at": payload.get("saved_at"), "artifact": payload.get("artifact")})
    return rows


def save_brief(cycle_id: str, turn: str, role: str, text: str) -> Path:
    path = cycle_dir(cycle_id) / "briefs" / f"{validate_name(turn, 'turn')}-{validate_name(role, 'role')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, text)
    return path


def append_usage(cycle_id: str, row: Dict[str, Any]) -> None:
    path = cycle_dir(cycle_id) / "usage.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def read_usage(cycle_id: str) -> List[Dict[str, Any]]:
    path = cycle_dir(cycle_id) / "usage.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def load_sessions() -> Dict[str, Any]:
    return read_json(sessions_path(), {}) or {}


def save_session(market: str, session_id: str, rules_version: str) -> None:
    data = load_sessions()
    data[market] = {"session_id": session_id, "rules_version": rules_version, "updated_at": time.time()}
    write_json(sessions_path(), data)


def iter_cycles(limit: int = 50) -> Iterable[Dict[str, Any]]:
    directory = cycles_dir()
    if not directory.exists():
        return []
    rows = []
    for path in directory.iterdir():
        if not path.is_dir() or not _CYCLE.match(path.name):
            continue
        state = read_json(path / "state.json", {}) or {}
        rows.append({"cycle_id": path.name, **state})
    rows.sort(key=lambda row: row.get("started_at") or "", reverse=True)
    return rows[: max(1, int(limit))]
