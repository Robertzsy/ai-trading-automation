"""Loopback HTTP command API for the investment engine.

Read surface: health, status, portfolio, market data, screening, optimizer,
reports, macro, mandate. Command surface: POST /api/commands/issue (the same
command facade as the CLI). The DSH tools bridge (app/plugins) consumes this
API; it owns no AI.
"""
from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hmac import compare_digest
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlsplit

from engine.server_mode import is_server_mode

logger = logging.getLogger("ai-trading-automation.api")


def _api_token() -> str:
    # Accept the pre-rename variable too: a shortcut or launcher created by an
    # older build may still export IA_ACCESS_TOKEN.
    return (os.getenv("ATA_ACCESS_TOKEN") or os.getenv("IA_ACCESS_TOKEN") or "").strip()


def _drain_body(handler: BaseHTTPRequestHandler, limit: int = 1_000_000) -> None:
    """Consume an unread request body.

    A handler that answers without reading the body (e.g. the 404 arm, or a
    405/413 rejection) leaves unread bytes in the socket. On Windows the
    subsequent connection teardown then aborts in-flight client reads with
    WinError 10053 (``ConnectionAbortedError``) — an intermittent failure that
    showed up as a ~25% flake in the API tests. Draining first keeps the
    response/teardown ordering deterministic.
    """
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return
    if length <= 0:
        return
    if length > limit:
        # Do not buffer an absurd body just to discard it; the connection is
        # about to close anyway and the caller has already rejected it.
        return
    try:
        handler.rfile.read(length)
    except Exception:  # noqa: BLE001 - best-effort; never fail the response
        pass


def _read_json(handler: BaseHTTPRequestHandler, limit: int = 1_000_000) -> Optional[Dict[str, Any]]:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0 or length > limit:
        # Reject only after consuming a bounded body, otherwise Windows can
        # reset the connection before the client receives the JSON error.
        _drain_body(handler, limit=32_000_000)
        handler.close_connection = True
        return None
    try:
        payload = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _query(handler: BaseHTTPRequestHandler) -> Dict[str, str]:
    parsed = urlsplit(handler.path)
    values = parse_qs(parsed.query)
    return {key: value[-1] for key, value in values.items() if value}


def _latest_optimizer_file(market: str) -> Optional[Dict[str, Any]]:
    from engine.paths import runtime_dir

    directory = runtime_dir() / "optimizer"
    if not directory.exists():
        return None
    files = sorted(directory.glob(f"*-{market}.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not files:
        return None
    try:
        payload = json.loads(files[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"file": files[0].name, "error": "unreadable"}
    if isinstance(payload, dict):
        payload = dict(payload)
    return {"file": files[0].name, **payload} if isinstance(payload, dict) else {"file": files[0].name, "result": payload}


class _Handler(BaseHTTPRequestHandler):
    from engine.version import __version__ as _product_version
    server_version = "AiTradingAutomationEngine/" + _product_version

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _complete_setup(self, payload: Dict[str, Any]) -> None:
        """First-run setup: initialize the paper account, optionally import
        legacy data, then write the setup marker that releases the desktop
        shell to start the autonomous engine."""
        from engine.paths import runtime_dir
        from engine.portfolio import account

        if not account.exists():
            account.save({"version": 2, "multiMarket": True, "accounts": {
                market: {"totalCapital": 500000, "cash": 500000, "holdings": [], "tradeHistory": []}
                for market in ["cn", "hk", "us", "etf"]
            }, "fxRates": {"USD_CNY": 7.2, "HKD_CNY": 0.92}})
            logger.info("setup: initialized paper account")
        source = str(payload.get("import_from", "")).strip()
        if source:
            from engine.migration import plan_migration, run_migration

            items = [item.strip() for item in str(payload.get("items", "")).split(",") if item.strip()] or None
            logger.info("setup: importing legacy data from %s (items=%s)", source, items or "all")
            plan_migration(source)
            run_migration(source, items)
        marker = runtime_dir() / "setup.complete"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("completed", encoding="utf-8")

    def _authorized(self) -> bool:
        token = _api_token()
        if not token:
            return not is_server_mode()  # plain loopback dev mode
        supplied = self.headers.get("X-ATA-Token") or self.headers.get("X-IA-Token") or ""
        return compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send(403, {"ok": False, "error": "invalid access token"})
            return
        path = urlsplit(self.path).path
        if is_server_mode() and path.startswith("/api/credentials/"):
            self._send(403, {"ok": False, "error": "Credentials are managed by the server administrator"})
            return
        try:
            self._route_get(path)
        except Exception as exc:  # noqa: BLE001 - the caller needs the message
            logger.exception("GET %s failed", path)
            self._send(500, {"ok": False, "error": str(exc)[:1000]})

    def _route_get(self, path: str) -> None:
        from engine.api import desk_routes

        if desk_routes.handle_get(self, path):
            return
        if path == "/api/locale":
            from engine.localization import locale_preference, ui_language
            self._send(200, {"ok":True, "language":locale_preference(), "resolved_language":ui_language()})
            return
        if path == "/api/health":
            from engine.version import __version__

            self._send(200, {"ok": True, "service": "ai-trading-automation-engine", "version": __version__, "pid": os.getpid()})
            return
        if path == "/api/status":
            from engine.investment.status import runtime_status

            self._send(200, {"ok": True, **runtime_status()})
            return
        if path.startswith("/api/portfolio/"):
            market = path.rsplit("/", 1)[-1].strip().lower()
            if market not in {"cn", "hk", "us", "etf"}:
                self._send(400, {"ok": False, "error": "market 必须是 cn、hk、us 或 etf"})
                return
            from engine.portfolio import account

            self._send(200, {"ok": True, "market": market, **account.account(market)})
            return
        if path in {"/api/market/realtime", "/api/market/snapshot"}:
            symbol = _query(self).get("symbol", "").strip()
            if not symbol:
                self._send(400, {"ok": False, "error": "missing symbol"})
                return
            from engine.data import fetcher

            data = fetcher.realtime(symbol) if path.endswith("/realtime") else fetcher.snapshot(symbol)
            self._send(200, {"ok": True, "symbol": symbol, **data})
            return
        if path == "/api/market/history":
            values = _query(self)
            symbol = values.get("symbol", "").strip()
            if not symbol:
                self._send(400, {"ok": False, "error": "missing symbol"})
                return
            try:
                lookback = max(0, min(1023, int(values.get("lookback", "60"))))
            except ValueError:
                lookback = 60
            from engine.data import fetcher

            self._send(200, {"ok": True, "symbol": symbol, "lookback": lookback, **fetcher.history(symbol, lookback=lookback)})
            return
        if path == "/api/research/search-cache":
            values = _query(self)
            from engine.research.search_cache import load

            try:
                result = load(
                    values.get("market", ""),
                    values.get("symbol", ""),
                    values.get("query", ""),
                    values.get("day", ""),
                )
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **result})
            return
        if path == "/api/research/plan":
            values = _query(self)
            from engine.research.plan_cache import load_plan

            try:
                result = load_plan(values.get("market", ""), values.get("symbol", ""), values.get("day", ""), language=values.get("language", "zh"), template=values.get("template", "legacy"))
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **result})
            return
        if path == "/api/research/fundamentals":
            values = _query(self)
            market, symbol = values.get("market", "").strip().lower(), values.get("symbol", "").strip()
            if market not in {"cn", "hk", "us", "etf"} or not symbol:
                self._send(400, {"ok": False, "error": "market and symbol are required"})
                return
            from engine.data.fundamentals import fetch_fundamentals
            from engine.data.providers.base import SymbolNotSupported

            try:
                payload = fetch_fundamentals(market, symbol)
            except SymbolNotSupported:
                self._send(400, {"ok": False, "error": "symbol does not match market"})
                return
            self._send(200, {"ok": True, **payload})
            return
        if path == "/api/securities/search":
            from engine.data.securities import search_securities
            values = _query(self)
            try:
                payload = search_securities(values.get("q", ""), values.get("market", ""),
                                            int(values.get("limit", "8")))
            except (ValueError, TypeError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **payload})
            return
        if path == "/api/market/search":
            keyword = _query(self).get("q", "").strip()
            if not keyword:
                self._send(400, {"ok": False, "error": "missing q"})
                return
            from engine.data import fetcher

            self._send(200, {"ok": True, "keyword": keyword, "results": fetcher.search(keyword)})
            return
        if path == "/api/screening/run":
            # Trigger a fresh screening pass. The engine's own run_screening
            # command does the same thing synchronously (investment/service.py),
            # so the web entry point reuses that path rather than reimplementing
            # it. A screening pass loads the full market universe and takes tens
            # of seconds, so the UI must show progress; the server is a
            # ThreadingHTTPServer, so this occupies only its own request thread.
            # NOTE: must precede the /api/screening/<market> prefix arm below,
            # which would otherwise read "run" as a market name.
            values = _query(self)
            market = (values.get("market") or "").strip().lower()
            if market not in {"cn", "hk", "us", "etf"}:
                self._send(400, {"ok": False, "error": "market 必须是 cn、hk、us 或 etf"})
                return
            try:
                from engine.screening.preview import run_screening_preview

                raw_conditions = (values.get("conditions") or "").strip()
                conditions = None
                if raw_conditions:
                    try:
                        parsed = json.loads(raw_conditions)
                    except json.JSONDecodeError as exc:
                        self._send(400, {"ok": False, "error": f"conditions 不是合法 JSON: {exc}"})
                        return
                    if not isinstance(parsed, list) or not parsed:
                        self._send(400, {"ok": False, "error": "conditions 必须是非空 JSON 数组"})
                        return
                    conditions = parsed
                preview = run_screening_preview(market, conditions=conditions)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("screening run failed")
                self._send(500, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
                return
            audit = preview.get("audit") if isinstance(preview, dict) else None
            audit = audit if isinstance(audit, dict) else {}
            # One line per run: this is the only place a screening pass is
            # recorded, and without it a failed discovery is invisible in the
            # log (the store fallback warning is unrelated noise).
            logger.info(
                "screening run market=%s status=%s source=%s discovered=%s candidates=%s selected=%s backend=%s discovery_error=%s",
                market,
                audit.get("status"),
                audit.get("source"),
                audit.get("discovered_count"),
                audit.get("candidate_count"),
                len(preview.get("selected_symbols") or []) if isinstance(preview, dict) else 0,
                audit.get("storage_backend"),
                str(audit.get("discovery_error") or "")[:160],
            )
            self._send(200, {"ok": True, "market": market, "screening": preview})
            return
        if path.startswith("/api/screening/"):
            market = path.rsplit("/", 1)[-1].strip().lower()
            if market not in {"cn", "hk", "us", "etf"}:
                self._send(400, {"ok": False, "error": "market 必须是 cn、hk、us 或 etf"})
                return
            from datetime import datetime
            from zoneinfo import ZoneInfo

            from engine.config import cfg
            from engine.screening import latest_screening

            cached = latest_screening(market, now=datetime.now(ZoneInfo(cfg.schedule.get("timezone", "Asia/Shanghai"))), for_research=True)
            if cached is None:
                self._send(200, {"ok": True, "market": market, "cached": False, "screening": None})
                return
            self._send(200, {"ok": True, "market": market, "cached": True, "screening": {**cached, "selected_symbols": cached.get("research_symbols", []), "refresh_minutes": cfg.screening.get("refresh_minutes", 30)}})
            return
        if path.startswith("/api/optimizer/"):
            market = path.rsplit("/", 1)[-1].strip().lower()
            if market not in {"cn", "hk", "us", "etf"}:
                self._send(400, {"ok": False, "error": "market 必须是 cn、hk、us 或 etf"})
                return
            self._send(200, {"ok": True, "market": market, "optimizer": _latest_optimizer_file(market)})
            return
        if path == "/api/reports":
            values = _query(self)
            market = values.get("market", "").strip().lower()
            try:
                limit = max(1, min(50, int(values.get("limit", "10"))))
            except ValueError:
                limit = 10
            from engine.paths import runtime_dir

            directory = runtime_dir() / "reports"
            pattern = f"*-{market}-*.md" if market else "*.md"
            files = sorted(directory.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True) if directory.exists() else []
            rows = [{
                "file": path.name,
                "mtime": path.stat().st_mtime,
                "size": path.stat().st_size,
            } for path in files[:limit]]
            self._send(200, {"ok": True, "market": market or None, "reports": rows})
            return
        if path == "/api/reports/index":
            # Round-report index: one row per analysis round, newest first.
            # Registered before /api/reports/content only for readability; both
            # are exact paths so ordering is irrelevant.
            from engine.analysis_reports import read_index

            values = _query(self)
            try:
                limit = max(1, min(200, int(values.get("limit", "50"))))
            except ValueError:
                limit = 50
            rows = read_index(
                market=values.get("market", "").strip().lower(),
                limit=limit,
                status=values.get("status", "").strip().lower(),
            )
            self._send(200, {"ok": True, "reports": rows, "count": len(rows)})
            return
        if path == "/api/reports/content":
            # Report BODY. Previously unreachable over HTTP: /api/reports only
            # ever returned {file, mtime, size} and /api/reports/latest only
            # {file, generated_at}. Traversal is rejected inside the module.
            from engine.analysis_reports import read_report_content

            values = _query(self)
            try:
                payload = read_report_content(
                    cycle_id=values.get("cycle_id", "").strip(),
                    file=values.get("file", "").strip(),
                )
            except KeyError as exc:
                self._send(404, {"ok": False, "error": str(exc)})
                return
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **payload})
            return
        if path == "/api/reports/latest":
            market = _query(self).get("market", "").strip().lower()
            from engine.investment.status import _latest_report

            self._send(200, {"ok": True, "market": market or None, "report": _latest_report(market) if market else None})
            return
        if path == "/api/macro/latest":
            from engine.macro import latest_brief

            self._send(200, {"ok": True, **(latest_brief() or {"macro": None})})
            return
        if path == "/api/mandate":
            from engine.investment.mandate import get_mandate

            self._send(200, {"ok": True, "mandate": get_mandate()})
            return
        if path == "/api/analysis/latest":
            from engine.analysis_runs import latest

            market = _query(self).get("market", "").strip().lower()
            self._send(200, {"ok": True, "analysis": latest(market=market)})
            return
        if path == "/api/analysis/runs":
            from engine.analysis_runs import list_runs

            values = _query(self)
            market = values.get("market", "").strip().lower()
            try:
                limit = int(values.get("limit", "20"))
            except ValueError:
                limit = 20
            self._send(200, {"ok": True, "runs": list_runs(market=market, limit=limit, summary=values.get("view") == "summary")})
            return
        if path == "/api/analysis/evidence":
            from engine.analysis_reports import read_archived_stage

            values = _query(self)
            try:
                evidence = read_archived_stage(values.get("cycle_id", ""), values.get("stage", "shared_research"))
            except ValueError as error:
                self._send(400, {"ok": False, "error": str(error)})
                return
            self._send(200 if evidence is not None else 404, {"ok": evidence is not None, "evidence": evidence})
            return
        if path == "/api/analysis/run":
            from engine.analysis_runs import get

            cycle_id = _query(self).get("cycle_id", "").strip()
            if not cycle_id:
                self._send(400, {"ok": False, "error": "missing cycle_id"})
                return
            run = get(cycle_id)
            self._send(200 if run is not None else 404, {"ok": run is not None, "analysis": run})
            return
        if path == "/api/analysis/rounds/active":
            from engine import analysis_rounds

            self._send(200, {"ok": True, "rounds": analysis_rounds.active_rounds()})
            return
        if path == "/api/credentials/records":
            from engine.secret_store import read_credential_record, list_credential_records

            key = _query(self).get("key", "")
            try:
                self._send(200, {"ok": True, **(read_credential_record(key) if key else {"records": list_credential_records()})})
            except ValueError:
                self._send(400, {"ok": False, "error": "invalid credential record"})
            except Exception:
                logger.exception("credential record read failed")
                self._send(500, {"ok": False, "error": "credential record read failed"})
            return
        if path == "/api/credentials/resolve":
            ref = _query(self).get("ref", "").strip()
            if not ref:
                self._send(400, {"ok": False, "error": "missing ref"})
                return
            from engine.secret_store import load_secret

            value = load_secret(ref)
            self._send(200, {"ok": True, "ref": ref, "configured": value is not None, "value": value or ""})
            return
        if path == "/setup":
            from engine.api.setup_page import render_setup_page
            from engine.migration import detect_sources

            suggested = ""
            try:
                sources = detect_sources()
                if sources:
                    suggested = str(sources[0]["path"])
            except Exception:
                pass
            page = render_setup_page(suggested=suggested)
            body = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/config":
            from engine.config import cfg
            from engine.secret_store import redact_mapping

            self._send(200, {"ok": True, "config": redact_mapping(dict(cfg.raw))})
            return
        if path == "/api/setup/status":
            from engine.paths import runtime_dir

            self._send(200, {"ok": True, "first_run": not (runtime_dir() / "setup.complete").exists()})
            return
        # A POST routed here has an unread body; drain it before answering so
        # the Windows socket teardown cannot abort the client's read.
        _drain_body(self)
        self._send(404, {"ok": False, "error": "not found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            # Rejecting before reading the body must still drain it, or the
            # Windows teardown can abort the client's in-flight read (10053).
            _drain_body(self)
            self._send(403, {"ok": False, "error": "invalid access token"})
            return
        path = urlsplit(self.path).path
        if is_server_mode() and path.startswith("/api/credentials/"):
            _drain_body(self)
            self._send(403, {"ok": False, "error": "Credentials are managed by the server administrator"})
            return
        from engine.api import desk_routes

        if desk_routes.handle_post(self, path):
            return
        if path == "/api/locale":
            payload = _read_json(self) or {}
            try:
                from engine.localization import persist_ui_language
                persist_ui_language(payload.get("language"))
                self._send(200, {"ok":True,"language":payload.get("language")})
            except ValueError as exc:
                self._send(400, {"ok":False,"error_code":"INVALID_LANGUAGE","error":str(exc)})
            return
        if path == "/api/securities/refresh":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            from engine.data.securities import refresh_catalog
            try:
                result = refresh_catalog(str(payload.get("market", "")).lower())
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except Exception:
                logger.exception("security catalogue refresh failed")
                self._send(503, {"ok": False, "error": "股票目录更新失败，原目录已保留，请稍后手动重试"})
                return
            self._send(200, {"ok": True, **result})
            return
        if path == "/api/research/search-cache":
            payload = _read_json(self, limit=600_000)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            from engine.research.search_cache import save

            try:
                result = save(
                    str(payload.get("market", "")),
                    str(payload.get("symbol", "")),
                    str(payload.get("query", "")),
                    str(payload.get("day", "")),
                    payload.get("result") or {},
                )
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **result})
            return
        if path == "/api/research/plan":
            payload = _read_json(self, limit=25_000)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            from engine.research.plan_cache import save_plan

            try:
                result = save_plan(
                    str(payload.get("market", "")),
                    str(payload.get("symbol", "")),
                    str(payload.get("day", "")),
                    payload.get("plan", ""),
                    language=str(payload.get("language", "zh")), template=str(payload.get("template", "legacy")),
                )
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **result})
            return
        if path == "/api/analysis/rounds/start":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            try:
                from engine import analysis_rounds

                # Web-launched rounds are analysis-only: trading always waits
                # for the user's later explicit, approved submission.
                payload = dict(payload)
                payload["submit"] = False
                # An empty screening request runs screening in the round worker.
                symbols_source = str(payload.get("symbols_source") or "").strip().lower()
                symbols = payload.get("symbols", [])
                if not isinstance(symbols, list):
                    raise ValueError("symbols 必须是数组")
                if not symbols and symbols_source != "screening":
                    self._send(400, {"ok": False, "error": "手动分析必须提供 symbols：请先运行选股得到标准化候选列表（或直接传入用户点名的股票）"})
                    return
                payload["symbols"] = symbols
                self._send(200, analysis_rounds.start(payload))
            except (KeyError, ValueError) as exc:
                self._send(400, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            except Exception as exc:  # noqa: BLE001
                logger.exception("analysis round start failed")
                self._send(500, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            return
        if path.startswith("/api/analysis/runs/"):
            # Raw research archives may exceed the compact checkpoint limit.
            limit = 32_000_000 if path in {"/api/analysis/runs/archive", "/api/analysis/runs/checkpoint", "/api/analysis/runs/update"} else 1_000_000
            payload = _read_json(self, limit=limit)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            try:
                from engine import analysis_runs

                if path == "/api/analysis/runs/start":
                    result = analysis_runs.start_or_resume(payload)
                elif path == "/api/analysis/runs/update":
                    result = analysis_runs.update(payload)
                elif path == "/api/analysis/runs/checkpoint":
                    result = analysis_runs.commit_checkpoint(payload)
                elif path == "/api/analysis/runs/events":
                    # Fine-grained timeline events (subagent identity, logs,
                    # stage boundaries). Separate from /update because /update
                    # carries checkpoint semantics and is inert on terminal runs.
                    result = analysis_runs.apply_event(payload)
                elif path == "/api/analysis/runs/archive":
                    # Q4-B: the workflow's checkpoint payloads are truncated to
                    # 1600 chars by compact(); the launcher posts the raw stage
                    # results here so the full research text survives.
                    from engine import analysis_reports

                    directory = analysis_reports.archive_stage_results(
                        str(payload.get("cycle_id", "")), payload.get("stages") or {},
                    )
                    self._send(200, {"ok": True, "archive_dir": directory})
                    return
                elif path == "/api/analysis/runs/complete":
                    result = analysis_runs.finish(payload)
                elif path == "/api/analysis/runs/fail":
                    result = analysis_runs.finish(payload, failed=True)
                else:
                    self._send(404, {"ok": False, "error": "not found", "path": path})
                    return
                self._send(200, {"ok": True, "analysis": result})
            except (KeyError, ValueError) as exc:
                self._send(400, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            except Exception as exc:  # noqa: BLE001
                logger.exception("analysis run update failed")
                self._send(500, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            return
        if path == "/api/analysis/rounds/stop":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            try:
                from engine import analysis_runs

                cycle_id = str(payload.get("cycle_id", "")).strip()
                if not cycle_id:
                    self._send(400, {"ok": False, "error": "missing cycle_id"})
                    return
                # Analysis-only: cancelling never touches the account, because
                # web-launched rounds force submit=False and place no orders.
                result = analysis_runs.cancel(cycle_id, reason=str(payload.get("reason", ""))[:500])
                self._send(200, {"ok": True, "analysis": result})
            except (KeyError, ValueError) as exc:
                self._send(400, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            except Exception as exc:  # noqa: BLE001
                logger.exception("analysis round stop failed")
                self._send(500, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            return
        if self.path == "/api/credentials/records":
            payload = _read_json(self)
            if payload is None or not isinstance(payload.get("revision"), str):
                self._send(400, {"ok": False, "error": "record revision is required"})
                return
            from engine.secret_store import write_credential_record

            try:
                accepted = write_credential_record(str(payload.get("key", "")), payload.get("record"), payload["revision"])
                self._send(200 if accepted else 409, {"ok": accepted, **({} if accepted else {"error": "credential record changed"})})
            except (ValueError, TypeError):
                self._send(400, {"ok": False, "error": "invalid credential record"})
            except Exception:
                logger.exception("credential record write failed")
                self._send(500, {"ok": False, "error": "credential record write failed"})
            return
        if self.path == "/api/credentials/set":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            ref = str(payload.get("ref", "")).strip()
            if not ref:
                self._send(400, {"ok": False, "error": "missing ref"})
                return
            try:
                from engine.secret_store import save_secret

                save_secret(ref, str(payload.get("value", "")))
                self._send(200, {"ok": True, "ref": ref, "configured": bool(str(payload.get("value", "")).strip())})
            except Exception as exc:  # noqa: BLE001
                logger.exception("credential set failed")
                self._send(500, {"ok": False, "error": str(exc)[:500]})
            return
        if self.path == "/api/credentials/unset":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            ref = str(payload.get("ref", "")).strip()
            from engine.secret_store import delete_secret

            delete_secret(ref)
            self._send(200, {"ok": True, "ref": ref, "configured": False})
            return
        if self.path == "/api/config/update":
            payload = _read_json(self)
            if payload is None:
                self._send(400, {"ok": False, "error": "invalid JSON body"})
                return
            try:
                from engine.config_api import apply_config_changes

                changes = payload.get("changes")
                result = apply_config_changes(changes)
                self._send(200, {"ok": True, "updated": result})
            except Exception as exc:  # noqa: BLE001
                logger.exception("config update failed")
                self._send(400, {"ok": False, "error": str(exc)[:800], "error_code":getattr(exc,"code","CONFIG_UPDATE_FAILED"), "error_params":getattr(exc,"params",{})})
            return
        if self.path == "/api/setup/complete":
            payload = _read_json(self) or {}
            try:
                self._complete_setup(payload)
                self._send(200, {"ok": True, "setup": "complete"})
            except Exception as exc:  # noqa: BLE001
                logger.exception("setup complete failed")
                self._send(500, {"ok": False, "error": str(exc)[:1000]})
            return
        if self.path != "/api/commands/issue":
            # Body not read yet: drain before answering, or the Windows teardown
            # aborts the client's in-flight read (WinError 10053).
            _drain_body(self)
            self._send(404, {"ok": False, "error": "not found", "path": self.path})
            return
        payload = _read_json(self)
        if payload is None:
            self._send(400, {"ok": False, "error": "invalid JSON body"})
            return
        command = payload.get("command")
        if not command:
            self._send(400, {"ok": False, "error": "missing command"})
            return
        try:
            from engine.investment.service import InvestmentAgentService

            result = InvestmentAgentService().issue(
                str(command),
                payload=payload.get("payload") or {},
                requested_by=str(payload.get("requested_by", "api"))[:80],
            )
            self._send(200, {"ok": True, **result})
        except Exception as exc:  # noqa: BLE001 - the caller needs the message
            logger.exception("command dispatch failed: %s", command)
            self._send(500, {"ok": False, "error": str(exc)[:1000]})


def serve(*, host: str = "127.0.0.1", port: int = 8790) -> None:
    if is_server_mode() and (host != "127.0.0.1" or not _api_token()):
        raise RuntimeError("The Linux engine requires a loopback address and an access token")
    logger.info("Starting engine command API on %s:%s", host, port)
    server = ThreadingHTTPServer((host, port), _Handler)
    from engine.api import desk_routes
    from engine.desk.storage import desk_root
    from engine.desk.store import DATABASE_NAME

    if (desk_root() / DATABASE_NAME).exists():
        try:
            desk_routes.service(server).restore_interrupted()
        except Exception:
            logger.exception("desk startup recovery failed")

    # Recovery scan runs only after the socket is bound/listening: resumed
    # headless rounds must be able to post their checkpoints back to THIS
    # server. Only the serve process hosts analysis workers, so only it scans.
    import threading

    def _startup_recovery() -> None:
        import time as _time

        _time.sleep(1.5)
        try:
            from engine import analysis_rounds

            analysis_rounds.recover_on_startup()
        except Exception:  # noqa: BLE001
            logger.exception("analysis round startup recovery failed")

    threading.Thread(target=_startup_recovery, name="analysis-rounds-recovery", daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if getattr(server, "desk_service", None) is not None:
            server.desk_service.close()
