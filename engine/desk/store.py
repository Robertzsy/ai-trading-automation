"""Transactional job, task and evidence storage for the analysis desk."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import storage


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


class Conflict(ValueError):
    """A request conflicts with an existing identity or state."""


DATABASE_NAME = "jobs-v1.sqlite3"


def is_desk_cycle(cycle_id: str) -> bool:
    """Identify existing Desk research receipts at the execution boundary."""
    if not cycle_id.startswith("cyc-"):
        return False
    try:
        cycle_id = storage.validate_cycle_id(cycle_id)
    except ValueError:
        return False
    if storage.load_state(cycle_id) is not None:
        return True
    path = storage.desk_root() / DATABASE_NAME
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return db.execute("SELECT 1 FROM cycles WHERE id = ?", (cycle_id,)).fetchone() is not None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS cycles (
    id TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT,
    payload TEXT NOT NULL,
    snapshot TEXT,
    rules TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    cycle_id TEXT NOT NULL REFERENCES cycles(id),
    id TEXT NOT NULL,
    spec TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    receipt TEXT,
    error TEXT,
    PRIMARY KEY (cycle_id, id)
);
CREATE TABLE IF NOT EXISTS evidence (
    cycle_id TEXT NOT NULL REFERENCES cycles(id),
    id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (cycle_id, id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    cycle_id TEXT NOT NULL REFERENCES cycles(id),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_cycle ON events(cycle_id, seq);
CREATE TABLE IF NOT EXISTS usage (
    cycle_id TEXT NOT NULL REFERENCES cycles(id),
    request_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (cycle_id, request_id)
);
"""


class DeskStore:
    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else storage.desk_root()
        self.path = self.root / DATABASE_NAME
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def transaction(self, *, write: bool = False):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    @staticmethod
    def find(db, cycle_id: str):
        return db.execute(
            "SELECT id, request_hash, status, owner, payload, created_at FROM cycles WHERE id = ?",
            (cycle_id,),
        ).fetchone()

    @classmethod
    def require(cls, db, cycle_id: str):
        row = cls.find(db, cycle_id)
        if row is None:
            raise KeyError("unknown cycle")
        return row

    @staticmethod
    def state(row) -> dict:
        return {"cycle_id": row["id"], "status": row["status"], **json.loads(row["payload"])}

    @staticmethod
    def rules(db, cycle_id: str) -> dict:
        return json.loads(db.execute("SELECT rules FROM cycles WHERE id = ?", (cycle_id,)).fetchone()[0])

    @staticmethod
    def snapshot(db, cycle_id: str) -> dict:
        payload = db.execute("SELECT snapshot FROM cycles WHERE id = ?", (cycle_id,)).fetchone()[0]
        return json.loads(payload) if payload else {}

    @staticmethod
    def task_rows(db, cycle_id: str) -> list[dict]:
        rows = db.execute(
            "SELECT id, spec, status, attempt_id, attempts, error FROM tasks WHERE cycle_id = ? ORDER BY rowid",
            (cycle_id,),
        )
        return [{**dict(row), **json.loads(row["spec"])} for row in rows]

    @staticmethod
    def put_tasks(db, cycle_id: str, tasks: list[dict]) -> None:
        db.executemany(
            "INSERT INTO tasks(cycle_id, id, spec) VALUES (?, ?, ?)",
            [(cycle_id, task["id"], encode(task)) for task in tasks],
        )

    @staticmethod
    def artifact_rows(db, cycle_id: str, *, bodies: bool = True) -> list[dict]:
        rows = db.execute(
            "SELECT id, spec, " + ("result" if bodies else "NULL") + " AS result, receipt FROM tasks "
            "WHERE cycle_id = ? AND status = 'done' ORDER BY rowid",
            (cycle_id,),
        )
        result = []
        for row in rows:
            spec = json.loads(row["spec"])
            receipt = json.loads(row["receipt"])
            artifact = {"artifact_id": row["id"], "turn": spec["turn"], "role": spec["role"],
                        "name": spec["name"], "symbol": spec["symbol"], "round": spec["round"],
                        "revision": spec["revision"], "saved_at": receipt["at"],
                        "input_artifact_ids": spec["dependencies"]}
            if bodies:
                artifact["artifact"] = json.loads(row["result"])
            result.append(artifact)
        return result

    @staticmethod
    def evidence_rows(db, cycle_id: str) -> list[dict]:
        return [json.loads(row["payload"]) for row in db.execute(
            "SELECT payload FROM evidence WHERE cycle_id = ? ORDER BY rowid", (cycle_id,),
        )]

    @staticmethod
    def put_evidence(db, cycle_id: str, row: dict) -> None:
        db.execute("INSERT INTO evidence(cycle_id, id, payload) VALUES (?, ?, ?)", (cycle_id, row["id"], encode(row)))

    @staticmethod
    def event(db, cycle_id: str, kind: str, **payload) -> None:
        db.execute("INSERT INTO events(cycle_id, payload) VALUES (?, ?)",
                   (cycle_id, encode({"type": kind, "at": now(), **payload})))

    @staticmethod
    def events(db, cycle_id: str, cursor: int) -> tuple[list[dict], int]:
        rows = list(db.execute(
            "SELECT seq, payload FROM events WHERE cycle_id = ? AND seq > ? ORDER BY seq LIMIT 200",
            (cycle_id, cursor),
        ))
        return ([{"seq": row["seq"], **json.loads(row["payload"])} for row in rows],
                rows[-1]["seq"] if rows else cursor)
