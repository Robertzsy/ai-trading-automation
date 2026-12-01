"""Loopback HTTP surface for the analysis desk (``/api/desk/*``).

The desk is an engine job: ``POST /api/desk/run`` returns a cycle id immediately and
the Lead runs in the background, so the chat that triggered it never receives the
process stream.  Everything the UI needs is available from the read routes below.
"""
from __future__ import annotations

import threading
from typing import Dict
from urllib.parse import parse_qs, urlsplit

_lock = threading.Lock()


def service(server):
    with _lock:
        if getattr(server, "desk_service", None) is None:
            from engine.desk import DeskService

            server.desk_service = DeskService(engine_url=f"http://127.0.0.1:{server.server_address[1]}")
        return server.desk_service


def _query(handler) -> Dict[str, str]:
    parsed = parse_qs(urlsplit(handler.path).query)
    return {key: values[0] for key, values in parsed.items() if values}


def _send_error(handler, status: int, message: str) -> None:
    handler._send(status, {"ok": False, "error": str(message)[:500]})


def _status_for(error):
    from engine.desk.store import Conflict

    if isinstance(error, Conflict):
        return 409
    if isinstance(error, KeyError):
        return 404
    return 400 if isinstance(error, ValueError) else 500


def handle_get(handler, path: str) -> bool:
    """Return True when the path belongs to the desk surface."""
    if not path.startswith("/api/desk/"):
        return False
    query = _query(handler)
    try:
        desk = service(handler.server)
        if path == "/api/desk/status":
            handler._send(200, {"ok": True, **desk.status(query.get("cycle_id", ""))})
            return True
        if path == "/api/desk/cycles":
            limit = int(query.get("limit") or 50)
            handler._send(200, {"ok": True, "cycles": desk.cycles(limit)})
            return True
        if path == "/api/desk/events":
            rows, next_cursor = desk.events(query.get("cycle_id", ""), max(0, int(query.get("cursor") or 0)))
            handler._send(200, {"ok": True, "events": rows, "cursor": next_cursor})
            return True
        if path == "/api/desk/artifacts":
            if query.get("artifact_id"):
                rows = desk.artifacts(query.get("cycle_id", ""))
                selected = next((row for row in rows if row["artifact_id"] == query["artifact_id"]), None)
                if not selected:
                    raise KeyError("unknown artifact")
                handler._send(200, {"ok": True, "artifact": selected})
            else:
                rows = desk.artifacts(query.get("cycle_id", ""), bodies=query.get("detail") != "false")
                handler._send(200, {"ok": True, "artifacts": rows})
            return True
        if path == "/api/desk/evidence":
            handler._send(200, {"ok": True, "evidence": desk.evidence(query.get("cycle_id", ""))})
            return True
        if path == "/api/desk/data":
            data = desk.data(query.get("cycle_id", ""))
            handler._send(200, {"ok": True, "data": data})
            return True
        if path == "/api/desk/contract":
            handler._send(200, {"ok": True,
                               "contract": desk.contract(query.get("name", ""), query.get("role", ""))})
            return True
        if path == "/api/desk/team":
            spec = desk.team_spec(query.get("team", ""), query.get("cycle_id", ""))
            handler._send(200, {"ok": True, "team": spec})
            return True
        if path == "/api/desk/usage":
            handler._send(200, {"ok": True, **desk.usage(query.get("cycle_id", ""))})
            return True
        if path == "/api/desk/rules":
            section = query.get("section") or "all"
            handler._send(200, {"ok": True, **desk.rules(section)})
            return True
        if path == "/api/desk/report":
            status = desk.status(query.get("cycle_id", ""))
            final = None
            if status["cycle"]["status"] == "completed":
                final = next((row["artifact"] for row in desk.artifacts(query.get("cycle_id", ""))
                              if row["name"] == "final_decision"), None)
            handler._send(200, {"ok": True, "cycle": status["cycle"], "final_decision": final,
                               "data_quality": status["data_quality"], "errors": status["errors"]})
            return True
    except Exception as error:  # noqa: BLE001 - the UI needs the message, not a traceback
        _send_error(handler, _status_for(error), error)
        return True
    _send_error(handler, 404, "unknown desk route")
    return True


def handle_post(handler, path: str) -> bool:
    if not path.startswith("/api/desk/"):
        return False
    from engine.api.server import _read_json

    payload = _read_json(handler)
    if not isinstance(payload, dict):
        _send_error(handler, 400, "JSON object required")
        return True
    try:
        desk = service(handler.server)
        if path == "/api/desk/run":
            result = desk.start_cycle(
                market=str(payload.get("market") or ""),
                symbols=payload.get("symbols"),
                as_of=payload.get("as_of"),
                label=str(payload.get("label") or "manual"),
                submit=bool(payload.get("submit", False)),
                cycle_id=payload.get("cycle_id"),
                output_language=payload.get("output_language"),
                symbols_source=payload.get("symbols_source", "user"),
                execution_mode=payload.get("execution_mode", "task_sessions"),
                debate_rounds=payload.get("debate_rounds"),
            )
            handler._send(200, {"ok": True, **result})
            return True
        if path == "/api/desk/artifact":
            handler._send(200, {"ok": True, **desk.submit_artifact(payload)})
            return True
        if path == "/api/desk/evidence":
            handler._send(200, {"ok": True, **desk.register_evidence(payload)})
            return True
        if path == "/api/desk/read":
            handler._send(200, {"ok": True, **desk.read_task_source(payload)})
            return True
        if path == "/api/desk/usage":
            handler._send(200, desk.record_usage(payload))
            return True
        if path == "/api/desk/resume":
            handler._send(200, {"ok": True, **desk.resume(str(payload.get("cycle_id") or ""))})
            return True
        if path == "/api/desk/cancel":
            handler._send(200, {"ok": True, **desk.cancel(str(payload.get("cycle_id") or ""))})
            return True
        if path == "/api/desk/rules/reload":
            handler._send(200, {"ok": True, **desk.reload_rules()})
            return True
    except Exception as error:  # noqa: BLE001
        _send_error(handler, _status_for(error), error)
        return True
    _send_error(handler, 404, "unknown desk route")
    return True
