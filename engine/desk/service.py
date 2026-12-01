"""A single background executor per desk cycle, with transactional submissions."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from engine.runtime_lock import ProcessLease

from . import budget, events, protocol, storage, teams
from .artifacts import EvidenceRegistry
from .bridge import DeskBridge, collect_snapshot, engine_address
from .data import (
    MARKET_ZONE, health, health_text, load_rules as load_data_rules, market_datetime,
    report_snapshot_facts, seed_evidence, symbol_code,
)
from .decision_checks import mandate_ratios
from .driver import Driver
from .rules import Rules, RuleStore
from .store import Conflict, DeskStore, digest, encode, now
from .validation import validate_submission

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "preparing", "running", "cancelling")
RECOVERABLE = {"failed", "interrupted", "escalated"}
DESK_EXECUTION_MODES = ("task_sessions", "lead_session", "serial_lead")


class DeskService:
    def __init__(self, *, engine_url=None, token=None, rules=None, app_dir=None,
                 bridge_factory=DeskBridge, snapshot_factory=collect_snapshot, root=None):
        self.engine_url = engine_url or engine_address()
        self.token = token if token is not None else (os.getenv("ATA_ACCESS_TOKEN") or os.getenv("IA_ACCESS_TOKEN") or "")
        self.rules_store = rules or RuleStore()
        self.app_dir = app_dir
        self._bridge_factory = bridge_factory
        self._snapshot_factory = snapshot_factory
        self._root = root
        self._store = None
        self._lock = threading.RLock()
        self._threads = {}
        self._capacity = threading.BoundedSemaphore(2)
        self._closed = threading.Event()

    @property
    def store(self) -> DeskStore:
        with self._lock:
            if self._store is None:
                self._store = DeskStore(self._root)
            return self._store

    def rules(self, section="all"):
        return self.rules_store.sections(section)

    def reload_rules(self):
        return {"ok": True, "version": self.rules_store.reload().version}

    def cycle_rules(self, db, cycle_id):
        frozen = self.store.rules(db, cycle_id)
        return Rules(**frozen["rules"], root=self.rules_store.root)

    def _frozen_rules(self):
        rules = self.rules_store.snapshot()
        fields = asdict(rules)
        fields.pop("root")
        app = Path(self.app_dir or os.getenv("AI_TRADING_AUTOMATION_APP_DIR") or Path(__file__).resolve().parents[2] / "app")
        skills = {}
        for role in rules.roles:
            path = app / "skills" / ("desk-" + role.replace("_", "-")) / "SKILL.md"
            if path.is_file():
                skills[role] = path.read_text(encoding="utf-8")
        return {"rules": fields, "data": load_data_rules(rules.root / "data.yaml"), "skills": skills}

    def start_cycle(self, *, market, symbols, as_of=None, mandate=None, label="manual",
                    submit=False, cycle_id=None, data=None, output_language=None,
                    symbols_source="user", execution_mode="task_sessions", debate_rounds=None):
        market = str(market or "").strip().lower()
        if market not in MARKET_ZONE:
            raise ValueError("unsupported market")
        if not isinstance(symbols, list) or any(not isinstance(symbol, str) for symbol in symbols):
            raise ValueError("symbols must be a list of security codes")
        symbols = list(dict.fromkeys(symbol_code(symbol, market) for symbol in symbols))
        if not 1 <= len(symbols) <= 8:
            raise ValueError("choose between 1 and 8 research symbols")
        if symbols_source not in ("user", "screening", "holding"):
            raise ValueError("invalid symbols_source")
        if execution_mode not in DESK_EXECUTION_MODES:
            raise ValueError("invalid desk execution_mode")
        if debate_rounds is not None and (type(debate_rounds) is not int or debate_rounds not in (1, 2)):
            raise ValueError("debate_rounds must be 1 or 2")
        if execution_mode == "serial_lead" and debate_rounds is not None:
            raise ValueError("serial_lead integrates opposing arguments into the verdict and has no fixed debate rounds")
        if submit:
            raise ValueError("this desk version creates analysis-only cycles")
        if mandate is not None and not isinstance(mandate, dict):
            raise ValueError("mandate must be an object")
        requested_language = output_language
        if output_language is None:
            from engine.localization import output_language as preferred_language

            output_language = preferred_language()
        if output_language not in ("zh", "en"):
            raise ValueError("output_language must be zh or en")
        market_now = datetime.now(ZoneInfo(MARKET_ZONE[market]))
        try:
            requested_day = date.fromisoformat(as_of) if as_of else market_now.date()
        except (ValueError, TypeError) as error:
            raise ValueError("as_of must be an ISO market date") from error
        if requested_day > market_now.date():
            raise ValueError("as_of is later than the current market date")
        historical = requested_day < market_now.date()
        cutoff = f"{requested_day}T23:59:59.999999" if historical else None
        cycle_id = storage.validate_cycle_id(cycle_id) if cycle_id else f"cyc-{requested_day:%Y%m%d}-{market}-{uuid4().hex}"
        request = {"market": market, "symbols": symbols, "as_of": as_of, "mandate": mandate,
                   "label": label, "output_language": requested_language, "symbols_source": symbols_source,
                   "fixture": data.get("data_version") if data is not None else None}
        if execution_mode != "task_sessions":
            request["execution_mode"] = execution_mode
        if debate_rounds is not None:
            request["debate_rounds"] = debate_rounds
        request_hash = digest(request)
        with self.store.transaction(write=True) as db:
            found = self.store.find(db, cycle_id)
            if found:
                if found["request_hash"] != request_hash:
                    raise Conflict("cycle_id already belongs to a different request")
                return self._status_payload(self.store.state(found), self.store.task_rows(db, cycle_id),
                                            db, duplicate=True)
            if storage.load_state(cycle_id):
                raise Conflict("cycle_id belongs to a historical analysis")
            frozen = self._frozen_rules()
            if execution_mode == "serial_lead":
                debate_rounds = 0
            if debate_rounds is not None and debate_rounds != frozen["rules"]["teams"]["debate"]["rounds"]:
                frozen["rules"]["teams"]["debate"]["rounds"] = debate_rounds
                frozen["rules"]["version"] = digest(frozen["rules"])[:16]
            stamp = now()
            state = {"market": market, "symbols": symbols, "as_of": requested_day.isoformat(),
                     "market_timezone": MARKET_ZONE[market], "historical": historical, "cutoff_at": cutoff,
                     "mandate_override": mandate, "label": str(label)[:120], "submit": False,
                     "symbols_source": symbols_source, "execution_status": "analysis_only",
                     "execution_mode": execution_mode, "debate_rounds": frozen["rules"]["teams"]["debate"]["rounds"],
                     "started_at": stamp, "finished_at": None,
                     "output_language": output_language, "rules_version": frozen["rules"]["version"]}
            db.execute("INSERT INTO cycles(id, request_hash, status, payload, snapshot, rules, created_at)"
                       " VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                       (cycle_id, request_hash, encode(state), encode(data) if data is not None else None,
                        encode(frozen), stamp))
            self.store.event(db, cycle_id, "cycle_queued", market=market, symbols=symbols,
                             rules_version=state["rules_version"])
            result = self._status_payload({"cycle_id": cycle_id, "status": "queued", **state}, [], db)
        self._launch(cycle_id)
        return result

    def _lease(self, cycle_id):
        return ProcessLease(self.store.root / "owners" / f"{cycle_id}.lock")

    def _launch(self, cycle_id):
        with self._lock:
            current = self._threads.get(cycle_id)
            if current and current.is_alive():
                return
            worker = threading.Thread(target=self._run, args=(cycle_id,), name=f"desk-{cycle_id}", daemon=True)
            self._threads[cycle_id] = worker
            worker.start()

    def _run(self, cycle_id):
        try:
            lease = self._lease(cycle_id)
            try:
                lease.acquire()
            except RuntimeError:
                return
            try:
                with self._capacity:
                    if not self._closed.is_set():
                        self._execute(cycle_id)
            finally:
                lease.release()
        finally:
            with self._lock:
                self._threads.pop(cycle_id, None)

    def _execute(self, cycle_id):
        owner = uuid4().hex
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, cycle_id)
            if row["status"] != "queued":
                return
            frozen = self.store.rules(db, cycle_id)
            state = self.store.state(row)
            rules = Rules(**frozen["rules"], root=self.rules_store.root)
            initial = "running" if state.get("data_version") else "preparing"
            db.execute("UPDATE cycles SET owner = ?, status = ? WHERE id = ?", (owner, initial, cycle_id))
            self.store.event(db, cycle_id, "cycle_started", status=initial)
        deadline = time.monotonic() + float(rules.limits.get("cycle_timeout_seconds", 2400))

        def stopped():
            from engine.trading.control import load_state

            with self.store.transaction() as db:
                row = self.store.require(db, cycle_id)
                active = row["owner"] == owner and row["status"] in ("preparing", "running")
            return not active or self._closed.is_set() or bool(load_state().get("kill_switch"))

        outcome, error = "completed", None
        try:
            if initial == "preparing":
                with self.store.transaction() as db:
                    snapshot = self.store.snapshot(db, cycle_id)
                snapshot = snapshot or self._snapshot_factory(state, frozen["data"], deadline, stopped)
                self._prepare(cycle_id, owner, snapshot, rules, stopped)
            bridge = self._bridge_factory(rules, engine_url=self.engine_url, token=self.token,
                                          market=state["market"], app_dir=self.app_dir)
            try:
                Driver(self, cycle_id, owner, rules, frozen["skills"], bridge, deadline, stopped).run()
            finally:
                bridge.close()
        except InterruptedError:
            outcome = "interrupted"
        except Conflict as failure:
            outcome, error = "escalated", str(failure)
        except Exception as failure:
            logger.exception("Desk cycle %s failed", cycle_id)
            outcome, error = "failed", f"{type(failure).__name__}: {failure}"
        finally:
            self._finish(cycle_id, owner, outcome, error)

    def _prepare(self, cycle_id, owner, snapshot, rules, stopped):
        if stopped():
            raise InterruptedError()
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, cycle_id)
            if row["owner"] != owner or row["status"] != "preparing":
                raise InterruptedError()
            state = json.loads(row["payload"])
            if (snapshot.get("market") != state["market"] or snapshot.get("as_of") != state["as_of"]
                    or set(snapshot.get("symbols", {})) != set(state["symbols"]) or not snapshot.get("data_version")):
                raise ValueError("data snapshot does not match this cycle")
            cutoff = snapshot.get("cutoff_at") or state["cutoff_at"] or now()
            snapshot["cutoff_at"] = cutoff
            issues = health(snapshot)
            blocked = {issue.get("symbol") for issue in issues["blocking"]}
            research_symbols = [symbol for symbol in state["symbols"] if symbol not in blocked and None not in blocked]
            selected = snapshot.get("mandate") or {}
            live_mandate = selected.get("raw") or selected
            override = state.pop("mandate_override", None)
            if override:
                # Test and internal callers can supply an explicitly versioned
                # hypothetical mandate. HTTP requests use the saved product one.
                live_mandate = override
            state.update({"data_version": snapshot["data_version"], "data_quality": snapshot.get("quality", []),
                          "data_health": health_text(snapshot), "cutoff_at": cutoff, "research_symbols": research_symbols,
                          "blocked_symbols": [symbol for symbol in state["symbols"] if symbol not in research_symbols],
                          "mandate": mandate_ratios(live_mandate, already_ratios=live_mandate.get("weight_unit") == "ratio")})
            db.execute("UPDATE cycles SET status = 'running', payload = ?, snapshot = ? WHERE id = ?",
                       (encode(state), encode(snapshot), cycle_id))
            for evidence in seed_evidence(snapshot):
                normalized = EvidenceRegistry().add({**evidence, "cycle_id": cycle_id})
                self.store.put_evidence(db, cycle_id, normalized)
            if research_symbols:
                self.store.put_tasks(db, cycle_id, protocol.compile_tasks(
                    rules, research_symbols, serial_lead=state.get("execution_mode") == "serial_lead",
                ))
            self.store.event(db, cycle_id, "data_prepared", data_version=state["data_version"],
                             blocked_symbols=state["blocked_symbols"])
        if not research_symbols:
            raise Conflict("no security has sufficient data for analysis")

    def _finish(self, cycle_id, owner, outcome, error):
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, cycle_id)
            if row["owner"] != owner:
                return
            if row["status"] == "cancelling":
                outcome, error = "cancelled", None
            elif outcome == "completed" and not self.store.artifact_rows(db, cycle_id, bodies=False):
                outcome, error = "escalated", "no accepted research artifacts"
            state = json.loads(row["payload"])
            state["finished_at"] = now()
            if error:
                state["errors"] = [{"error": error[:1000]}]
            if outcome == "cancelled":
                db.execute("UPDATE tasks SET status = 'cancelled' WHERE cycle_id = ? AND status IN ('pending', 'running')",
                           (cycle_id,))
            else:
                db.execute("UPDATE tasks SET status = 'failed' WHERE cycle_id = ? AND status = 'running'", (cycle_id,))
            db.execute("UPDATE cycles SET status = ?, owner = NULL, payload = ? WHERE id = ?",
                       (outcome, encode(state), cycle_id))
            self.store.event(db, cycle_id, "cycle_end", status=outcome, error=error)

    def restore_interrupted(self):
        with self.store.transaction() as db:
            stale = [row["id"] for row in db.execute(
                "SELECT id FROM cycles WHERE status IN ('queued', 'preparing', 'running', 'cancelling')")]
        for cycle_id in stale:
            lease = self._lease(cycle_id)
            try:
                lease.acquire()
            except RuntimeError:
                continue
            try:
                with self.store.transaction(write=True) as db:
                    row = self.store.require(db, cycle_id)
                    if row["status"] not in ACTIVE:
                        continue
                    status = "cancelled" if row["status"] == "cancelling" else "interrupted"
                    state = json.loads(row["payload"])
                    state["finished_at"] = now()
                    db.execute("UPDATE cycles SET status = ?, owner = NULL, payload = ? WHERE id = ?",
                               (status, encode(state), cycle_id))
                    self.store.event(db, cycle_id, "cycle_end", status=status, recovered=True)
            finally:
                lease.release()

    def close(self):
        self._closed.set()
        with self._lock:
            workers = list(self._threads.values())
        for worker in workers:
            worker.join(2)

    def resume(self, cycle_id):
        cycle_id = storage.validate_cycle_id(cycle_id)
        with self._lock:
            worker = self._threads.get(cycle_id)
            if worker and worker.is_alive():
                return self.status(cycle_id)
            lease = self._lease(cycle_id)
            try:
                lease.acquire()
            except RuntimeError:
                return self.status(cycle_id)
            try:
                with self.store.transaction(write=True) as db:
                    row = self.store.require(db, cycle_id)
                    state = json.loads(row["payload"])
                    tasks = self.store.task_rows(db, cycle_id)
                    if row["status"] not in RECOVERABLE or (tasks and not state.get("research_symbols")):
                        return self._status_payload(self.store.state(row), tasks, db)
                    if not state.get("research_symbols"):
                        state["data_version"] = None
                        db.execute("DELETE FROM evidence WHERE cycle_id = ?", (cycle_id,))
                        db.execute("UPDATE cycles SET snapshot = NULL WHERE id = ?", (cycle_id,))
                    state["finished_at"] = None
                    state.pop("errors", None)
                    db.execute("UPDATE cycles SET status = 'queued', payload = ? WHERE id = ?", (encode(state), cycle_id))
                    db.execute("UPDATE tasks SET status = 'pending', attempts = 0, attempt_id = NULL, error = NULL"
                               " WHERE cycle_id = ? AND status NOT IN ('done', 'skipped')", (cycle_id,))
                    self.store.event(db, cycle_id, "cycle_queued", resumed=True)
            finally:
                lease.release()
            self._launch(cycle_id)
        return self.status(cycle_id)

    def cancel(self, cycle_id):
        cycle_id = storage.validate_cycle_id(cycle_id)
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, cycle_id)
            if row["status"] in ("queued", "preparing", "running"):
                status = "cancelling" if row["owner"] else "cancelled"
                state = json.loads(row["payload"])
                if status == "cancelled":
                    state["finished_at"] = now()
                db.execute("UPDATE cycles SET status = ?, payload = ? WHERE id = ?", (status, encode(state), cycle_id))
                self.store.event(db, cycle_id, "cancel_requested", status=status)
        return self.status(cycle_id)

    def _attempt(self, db, payload):
        cycle_id = storage.validate_cycle_id(payload.get("cycle_id"))
        row = self.store.require(db, cycle_id)
        task = db.execute("SELECT * FROM tasks WHERE cycle_id = ? AND id = ?",
                          (cycle_id, str(payload.get("task_id") or ""))).fetchone()
        attempt_id = payload.get("attempt_id")
        if task is None or not attempt_id or task["attempt_id"] != attempt_id:
            raise Conflict("unknown or expired desk task attempt")
        return cycle_id, row, task

    def submit_artifact(self, payload):
        artifact = payload.get("artifact")
        if not isinstance(artifact, dict):
            raise ValueError("artifact must be an object")
        serialized = encode(artifact)
        with self.store.transaction(write=True) as db:
            cycle_id, row, task = self._attempt(db, payload)
            if task["status"] == "done":
                if task["result"] != serialized:
                    raise Conflict("accepted artifact cannot be overwritten")
                return {**json.loads(task["receipt"]), "duplicate": True}
            if row["status"] != "running" or task["status"] != "running":
                raise Conflict("cycle or task is no longer accepting artifacts")
            state, spec = self.store.state(row), json.loads(task["spec"])
            snapshot = self.store.snapshot(db, cycle_id)
            report, gate_rows = validate_submission(
                self.cycle_rules(db, cycle_id), state, snapshot, spec, artifact,
                self.store.evidence_rows(db, cycle_id), self.store.artifact_rows(db, cycle_id),
            )
            receipt = {"ok": True, "accepted": report.ok, "errors": report.errors, "warnings": report.warnings,
                       "gate": gate_rows, "artifact_id": task["id"], "at": now()}
            if report.ok:
                db.execute("UPDATE tasks SET status = 'done', result = ?, receipt = ?, error = NULL"
                           " WHERE cycle_id = ? AND id = ?", (serialized, encode(receipt), cycle_id, task["id"]))
                if spec["name"] == "review_note":
                    self._apply_review(db, cycle_id, state, spec, artifact)
                elif (spec["name"] == "portfolio_draft" and state.get("execution_mode") == "serial_lead"
                      and any(row["action"] in {"BUY", "SELL"} for row in artifact["decisions"])):
                    self._queue_independent_risk(db, cycle_id)
                self.store.event(db, cycle_id, "artifact_committed", task_id=task["id"], turn=spec["turn"],
                                 role=spec["role"], symbol=spec["symbol"], round=spec["round"], name=spec["name"],
                                 attempt_id=task["attempt_id"])
            else:
                db.execute("UPDATE tasks SET error = ? WHERE cycle_id = ? AND id = ?",
                           (encode(report.errors), cycle_id, task["id"]))
                self.store.event(db, cycle_id, "artifact_rejected", task_id=task["id"], errors=report.errors)
            return receipt

    def _apply_review(self, db, cycle_id, state, spec, artifact):
        if artifact["verdict"] == "blocked":
            symbol = spec["symbol"]
            state.pop("cycle_id")
            state.pop("status")
            state["research_symbols"].remove(symbol)
            state["blocked_symbols"].append(symbol)
            gap = {"code": "research_gap", "severity": "block", "source": "review", "symbol": symbol,
                   "message": f"{symbol}: " + " / ".join(artifact.get("gaps") or artifact["conflicts"])}
            state["data_quality"].append(gap)
            db.execute("UPDATE cycles SET payload = ? WHERE id = ?", (encode(state), cycle_id))
            tasks = self.store.task_rows(db, cycle_id)
            skipped = {task["id"] for task in tasks if task["symbol"] == symbol and task["status"] == "pending"}
            db.executemany("UPDATE tasks SET status = 'skipped' WHERE cycle_id = ? AND id = ?",
                           [(cycle_id, key) for key in skipped])
            for task in tasks:
                if task["symbol"] is None and skipped.intersection(task["dependencies"]):
                    updated = json.loads(task["spec"])
                    updated["dependencies"] = [key for key in updated["dependencies"] if key not in skipped]
                    db.execute("UPDATE tasks SET spec = ? WHERE cycle_id = ? AND id = ?",
                               (encode(updated), cycle_id, task["id"]))
            self.store.event(db, cycle_id, "security_blocked", symbol=symbol, issue=gap)
            return
        if not artifact["followups"]:
            return
        followups = [
            protocol.task_spec("review", row["role"], "research_note", symbol=spec["symbol"], revision=1,
                               dependencies=[spec["id"], *spec["dependencies"]], question=row["question"])
            for row in artifact["followups"]
        ]
        self.store.put_tasks(db, cycle_id, followups)
        extra = [task["id"] for task in followups]
        for task in self.store.task_rows(db, cycle_id):
            if task["symbol"] == spec["symbol"] and task["turn"] == "debate":
                updated = json.loads(task["spec"])
                updated["dependencies"].extend(extra)
                db.execute("UPDATE tasks SET spec = ? WHERE cycle_id = ? AND id = ?",
                           (encode(updated), cycle_id, task["id"]))

    def _queue_independent_risk(self, db, cycle_id):
        rows = self.store.task_rows(db, cycle_id)
        task = next(row for row in rows if row["name"] == "risk_review")
        spec = json.loads(task["spec"])
        check = protocol.task_spec(
            "risk", "risk_conservative", "risk_view", dependencies=spec["dependencies"],
            question="独立核查拟议增减仓的最强反证、风险边界和失效条件。",
        )
        self.store.put_tasks(db, cycle_id, [check])
        spec["dependencies"].append(check["id"])
        db.execute("UPDATE tasks SET spec = ? WHERE cycle_id = ? AND id = ?",
                   (encode(spec), cycle_id, task["id"]))
        self.store.event(db, cycle_id, "independent_risk_queued", task_id=check["id"], trigger="allocation_change")

    def register_evidence(self, payload):
        with self.store.transaction(write=True) as db:
            cycle_id, row, task = self._attempt(db, payload)
            if row["status"] != "running" or task["status"] != "running":
                raise Conflict("cycle or task is no longer accepting evidence")
            spec, state = json.loads(task["spec"]), self.store.state(row)
            from .evidence import evidence_from_task

            evidence = evidence_from_task(payload, spec, state, self.store.evidence_rows(db, cycle_id))
            exists = db.execute("SELECT 1 FROM evidence WHERE cycle_id = ? AND id = ?",
                                (cycle_id, evidence["id"])).fetchone()
            if not exists:
                self.store.put_evidence(db, cycle_id, evidence)
            return {"ok": True, "evidence": evidence}

    def read_task_source(self, payload):
        with self.store.transaction() as db:
            cycle_id, row, task = self._attempt(db, payload)
            if row["status"] != "running" or task["status"] != "running":
                raise Conflict("cycle or task is no longer reading sources")
            spec = json.loads(task["spec"])
            source_id = str(payload.get("id") or "")
            section = payload.get("section")
            if section is not None and (not source_id.startswith("DATA:")
                                        or section not in ("quote", "bars", "indicators", "fundamentals")):
                raise ValueError("section must select quote, bars, indicators or fundamentals from a DATA source")
            if source_id.startswith("DATA:"):
                symbol = source_id.removeprefix("DATA:")
                if symbol in self.store.state(row)["research_symbols"] and spec["symbol"] in (None, symbol):
                    snapshot = self.store.snapshot(db, cycle_id)
                    packet = snapshot["symbols"][symbol]
                    data = packet if section is None else {section: packet.get(section)}
                    return {"kind": "data", "data_version": snapshot["data_version"], "data": data}
            elif source_id.startswith("EV-"):
                evidence = db.execute("SELECT payload FROM evidence WHERE cycle_id = ? AND id = ?",
                                      (cycle_id, source_id)).fetchone()
                if evidence:
                    body = json.loads(evidence["payload"])
                    if spec["symbol"] is None or body.get("symbol") in (None, spec["symbol"]):
                        return {"kind": "evidence", "evidence": body}
            elif source_id in spec["dependencies"]:
                artifact = db.execute("SELECT result FROM tasks WHERE cycle_id = ? AND id = ? AND status = 'done'",
                                      (cycle_id, source_id)).fetchone()
                if artifact:
                    return {"kind": "artifact", "artifact_id": source_id, "artifact": json.loads(artifact["result"])}
            raise KeyError("source is unavailable to this desk task")

    def record_usage(self, payload):
        with self.store.transaction(write=True) as db:
            cycle_id, _, task = self._attempt(db, payload)
            spec = json.loads(task["spec"])
            request_id = str(payload.get("request_id") or "")[:160]
            if not request_id or not isinstance(payload.get("usage"), dict):
                raise ValueError("request identity and usage required")
            recorded = payload["usage"]
            usage = budget.normalize(recorded)
            native_searches = recorded.get("native_searches")
            if isinstance(native_searches, int) and native_searches >= 0:
                usage["native_searches"] = native_searches
            usage.update({"role": spec["role"], "turn": spec["turn"], "task_id": task["id"],
                          "attempt_id": task["attempt_id"], "channel": payload.get("channel", "model")})
            if payload.get("session_id"):
                usage["session_id"] = str(payload["session_id"])[:80]
            db.execute("INSERT OR IGNORE INTO usage(cycle_id, request_id, payload) VALUES (?, ?, ?)",
                       (cycle_id, f"{task['attempt_id']}:{request_id}", encode(usage)))
            return {"ok": True}

    def _status_payload(self, state, task_rows, db=None, **extra):
        cycle_id = state["cycle_id"]
        turns = {}
        for task in task_rows:
            stage = turns.setdefault(task["turn"], {"done": 0, "total": 0, "active": 0, "failed": 0, "skipped": 0})
            stage["total"] += 1
            stage["done"] += task["status"] == "done"
            stage["active"] += task["status"] == "running"
            stage["failed"] += task["status"] == "failed"
            stage["skipped"] += task["status"] == "skipped"
        for stage in turns.values():
            stage["status"] = ("done" if stage["done"] + stage["skipped"] == stage["total"] else "running" if stage["active"]
                               else "blocked" if stage["failed"] else "pending")
        if db is None:
            turns = state.get("turns") or {}
            artifact_names = list(state.get("artifacts", {}))
            evidence_count = len(state.get("evidence", []))
        else:
            artifact_names = list(dict.fromkeys(task["name"] for task in task_rows if task["status"] == "done"))
            evidence_count = db.execute("SELECT count(*) FROM evidence WHERE cycle_id = ?", (cycle_id,)).fetchone()[0]
        cycle = {key: state.get(key) for key in ("market", "symbols", "as_of", "cutoff_at", "status", "rules_version",
                 "started_at", "finished_at", "label", "submit", "data_version", "data_health", "execution_status",
                 "blocked_symbols", "output_language", "execution_mode", "debate_rounds")}
        cycle["turn"] = next((turn for turn, value in turns.items() if value.get("status") != "done"), "done")
        cycle["turn_index"] = sum(value.get("status") == "done" for value in turns.values())
        cycle["turns_total"] = len(turns) or 8
        return {"cycle_id": cycle_id, "cycle": cycle, "data_quality": state.get("data_quality", []), "turns": turns,
                "artifacts": artifact_names, "evidence_count": evidence_count, "errors": state.get("errors", []),
                "escalation": state.get("escalation"), **extra}

    def status(self, cycle_id):
        cycle_id = storage.validate_cycle_id(cycle_id)
        with self.store.transaction() as db:
            row = self.store.find(db, cycle_id)
            if row:
                tasks = self.store.task_rows(db, cycle_id)
                public = [{key: task[key] for key in ("id", "turn", "role", "name", "symbol", "round", "revision",
                           "status", "attempts", "error")} for task in tasks]
                return self._status_payload(self.store.state(row), tasks, db, usage=self._usage(db, cycle_id),
                                            tasks=public)
        state = storage.load_state(cycle_id)
        if not state:
            raise KeyError("unknown cycle")
        return self._status_payload({"cycle_id": cycle_id, **state}, [], usage=budget.summary(cycle_id), historical=True)

    def data(self, cycle_id):
        with self.store.transaction() as db:
            if self.store.find(db, storage.validate_cycle_id(cycle_id)):
                return self.store.snapshot(db, cycle_id)
        return (storage.load_state(cycle_id) or {}).get("data") or {}

    def report(self, cycle_id):
        status = self.status(cycle_id)
        cycle = status["cycle"]
        final = None
        facts, independent = [], []
        if cycle["status"] == "completed":
            artifacts = self.artifacts(cycle_id)
            final = next((row["artifact"] for row in artifacts if row["name"] == "final_decision"), None)
            risk = next((row["artifact"] for row in artifacts if row["name"] == "risk_review"), {})
            buy_limits = {row["symbol"]: row["max_buy_price"] for row in risk.get("constraints", [])
                          if "max_buy_price" in row}
            if final and buy_limits:
                # Keep the accepted model artifacts intact. The report carries the authoritative risk limit.
                final = {**final, "decisions": [
                    {**row, "max_buy_price": buy_limits[row["symbol"]]}
                    if row["action"] == "BUY" and row["symbol"] in buy_limits else row
                    for row in final["decisions"]
                ]}
            if final and cycle.get("execution_mode") == "serial_lead":
                facts = report_snapshot_facts(self.data(cycle_id), [row["symbol"] for row in final["decisions"]])
                independent = [row for row in artifacts if row["name"] == "risk_view"]
        return {"cycle": cycle, "final_decision": final, "data_quality": status["data_quality"],
                "errors": status["errors"], "snapshot_facts": facts, "independent_reviews": independent}

    def artifacts(self, cycle_id, *, bodies=True):
        with self.store.transaction() as db:
            if self.store.find(db, storage.validate_cycle_id(cycle_id)):
                return self.store.artifact_rows(db, cycle_id, bodies=bodies)
        rows = storage.list_artifacts(cycle_id)
        for row in rows:
            row["artifact_id"] = row["file"]
            if not bodies:
                row.pop("artifact", None)
        return rows

    def evidence(self, cycle_id):
        with self.store.transaction() as db:
            if self.store.find(db, storage.validate_cycle_id(cycle_id)):
                return self.store.evidence_rows(db, cycle_id)
        return (storage.load_state(cycle_id) or {}).get("evidence") or []

    def events(self, cycle_id, cursor=0):
        with self.store.transaction() as db:
            if self.store.find(db, storage.validate_cycle_id(cycle_id)):
                return self.store.events(db, cycle_id, cursor)
        return events.read(cycle_id, cursor)

    def _usage(self, db, cycle_id):
        return budget.summarize([json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM usage WHERE cycle_id = ?", (cycle_id,))])

    def usage(self, cycle_id):
        with self.store.transaction() as db:
            if self.store.find(db, storage.validate_cycle_id(cycle_id)):
                return self._usage(db, cycle_id)
        return budget.summary(cycle_id)

    def cycles(self, limit=50):
        limit = max(1, min(int(limit), 100))
        with self.store.transaction() as db:
            rows = db.execute("SELECT id, status, payload FROM cycles ORDER BY created_at DESC LIMIT ?", (limit,))
            recent = []
            for row in rows:
                state = self.store.state(row)
                status = self._status_payload(state, self.store.task_rows(db, row["id"]), db)
                recent.append({"cycle_id": row["id"], **status["cycle"]})
        legacy = [self._status_payload(row, []) for row in storage.iter_cycles(limit)]
        recent.extend({"cycle_id": row["cycle_id"], **row["cycle"], "historical": True} for row in legacy
                      if row.get("cycle_id"))
        return sorted(recent, key=lambda row: row.get("started_at") or "", reverse=True)[:limit]

    def contract(self, name, role_id=""):
        rules = self.rules_store.snapshot()
        schema = rules.artifacts.get(name)
        if not isinstance(schema, dict):
            raise KeyError(f"unknown artifact: {name}")
        role = rules.roles.get(role_id) if role_id else next(
            (row for row in rules.roles.values() if row.get("artifact") == name), {})
        return {"name": name, "role": (role or {}).get("id"), "required": schema.get("required", []),
                "additionalProperties": schema.get("additionalProperties", True), "fields": schema.get("properties", {}),
                "evidence_min": (role or {}).get("evidence_min", {})}

    def team_spec(self, team_id, cycle_id=""):
        rules = self.rules_store.snapshot()
        if cycle_id:
            cycle_id = storage.validate_cycle_id(cycle_id)
            with self.store.transaction() as db:
                if self.store.find(db, cycle_id):
                    rules = self.cycle_rules(db, cycle_id)
        return teams.compile_team(rules, rules.teams[team_id])
