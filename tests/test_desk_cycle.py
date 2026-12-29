"""Desk contracts exercised through the engine's loopback API and task executor."""
from __future__ import annotations

import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import yaml

from engine.api.server import ThreadingHTTPServer, _Handler, _read_json
from engine.desk.bridge import DeskBridge, TurnResult, resolve_dsh, resolve_node
from engine.desk.service import DeskService
from engine.paths import APP_ROOT

SYMBOLS = ["00700", "00005"]
ROLES = ["technical_analyst", "fundamentals_analyst", "news_analyst", "sentiment_analyst"]
TURNS = ["plan", "research", "review", "debate", "trade", "portfolio", "risk", "final"]
WATCH = {"action": "WATCH", "target_weight": 0.0, "confidence": 0.8, "reason": "fixture observation"}


def frozen_snapshot(state, *_):
    return {
        "schema_version": 1, "market": state["market"], "as_of": state["as_of"],
        "data_version": "fixture-snapshot", "quality": [],
        "portfolio": {"cash": 10000, "equity": 10000, "holdings": [], "weights": {}},
        "mandate": {"max_position_pct": 12, "max_total_position_pct": 75, "min_confidence": 0.6},
        "symbols": {symbol: {"quote": {"price": 100, "source": "fixture", "currency": "HKD",
                                      "last_trade_date": state["as_of"]}}
                    for symbol in state["symbols"]},
    }


def read_task(task):
    materials = task["prompt"].split("\n\n任务资料\n", 1)[1].split("\n\n角色要求\n", 1)[0]
    return json.loads(materials)


def output_for(task, ids, *, followup=False, blocked=False):
    data = read_task(task)
    spec, cycle = data["task"], data["cycle"]
    name, symbol = spec["name"], spec["symbol"]
    rows = [{"symbol": code, **WATCH} for code in cycle["symbols"]]
    evidence = {"evidence_ids": ids}
    if name == "cycle_plan":
        values = {"symbols": cycle["symbols"], "roles": ROLES, "risks": [], "open_questions": [],
                  "briefs": [{"goal": "fixture"}]}
    elif name == "research_note":
        facts = [{"claim": "fixture source", "as_of": cycle["as_of"], "evidence_id": ids[0]}] if ids else []
        values = {"stance": "neutral", "confidence": 0.8, "summary": "fixture study",
                  "facts": facts, "counter_evidence": ["opinions may differ"], **evidence}
        if not facts:
            values.update(stance="unknown", confidence=0, summary="Research gap: no dated reporting",
                          gaps=["No dated reporting"])
    elif name == "review_note":
        values = {"per_role": [], "conflicts": ["material data gap"] if blocked else [],
                  "followups": [{"role": ROLES[0], "question": "Check the lower bound"}] if followup else [],
                  "verdict": "blocked" if blocked else "followup_needed" if followup else "sufficient"}
    elif name == "debate_round":
        values = {"thesis": "distinct opening or reply", "points": ["first", "second"],
                  "rebuttal": ["address peer"] if spec["round"] > 1 else [], "falsify": "new facts", **evidence}
    elif name == "verdict":
        values = {"verdict": "neutral", "confidence": 0.8, "key_disagreements": [], "open_risks": [], **evidence}
    elif name == "trade_plan":
        values = {"upside_target": 110, "downside_stop": 90, "probability_up_20d": 0.6,
                  "probability_up_60d": 0.7, "expected_return_20d": 0.02, "expected_return_60d": 0.04,
                  "downside_20d": -0.1, "currency": "HKD", "falsify": "stop hit", **WATCH, **evidence}
    elif name == "portfolio_draft":
        values = {"cash_pct": 1, "turnover_pct": 0, "decisions": rows, "rationale": ["fixture cash"], **evidence}
    elif name == "risk_view":
        values = {"approved": True, "assessment": "fixture portfolio review", "adjustments": [], **evidence}
    elif name == "risk_review":
        values = {"summary": "fixture risk review", "managed_risks": [], "normal_uncertainties": [],
                  "decisions": rows, **evidence,
                  "hard_vetoes": [{"symbol": rows[0]["symbol"], "blocked_actions": ["BUY"], "reason": "risk",
                                   "evidence_ids": [ids[0]]}],
                  "constraints": [{"symbol": row["symbol"], "allowed_actions": ["WATCH"],
                                   "min_target_weight": 0, "max_target_weight": 0, "reason": "risk",
                                   "evidence_ids": [ids[0]]} for row in rows]}
    else:
        assert name == "final_decision"
        values = {"summary": "fixture report with a dated research conclusion and a verifiable risk constraint",
                  "risks": ["test uncertainty"], "falsify_conditions": ["source correction"],
                  "decisions": rows, **evidence}
    return {**task["metadata"], **values}


class RoleHost:
    def __init__(self, request, rules):
        self.rules = rules
        self.request = request
        self.assignments = []
        self.rejections = []
        self.fail = lambda _task: False
        self.check = lambda _task, _payload: None
        self.blocked_symbol = None
        self.request_followup = False
        self.fixture_reply = lambda _task: None

    def evidence(self, cycle_id, task, common):
        role = task["metadata"]["role"]
        minimum = self.rules.roles[role]["evidence_min"]
        source = "EV-DATA-" + (task["symbol"] or SYMBOLS[0]) + "-QUOTE"
        if role == "lead" and ":research_note:" in task["task_id"]:
            return [source]
        if role in ROLES:
            if role == "news_analyst":
                rows = self.request("/evidence?cycle_id=" + cycle_id)["evidence"]
                return [row["id"] for row in rows if row["symbol"] == task["symbol"] and row["kind"] == "search_excerpt"]
            return [source]
        if not task["symbol"]:
            # Portfolio-level evidence may need to survive a blocked first symbol.
            source = read_task(task)["evidence"][0]["id"]
        categories = [category for category, count in minimum.get("categories", {}).items()
                      for _ in range(count)]
        categories.extend(["test"] * (minimum.get("total", 0) - len(categories)))
        ids = []
        for index, category in enumerate(categories):
            evidence = {"title": category, "claim": f"{task['task_id']} fixture fact {index}",
                        "category": category, "source_ids": [source]}
            ids.append(self.request("/evidence", {**common, "evidence": evidence})["evidence"]["id"])
        return ids

    def dispatch(self, cycle_id, tasks, *, timeout, stopped):
        for task in tasks:
            self.assignments.append(task)
            if self.fail(task):
                continue
            common = {"cycle_id": cycle_id, "task_id": task["task_id"], "attempt_id": task["attempt_id"]}
            ids = self.evidence(cycle_id, task, common)
            name = read_task(task)["task"]["name"]
            decisions = output_for(task, ids, followup=self.request_followup and name == "review_note",
                                   blocked=name == "review_note" and task["symbol"] == self.blocked_symbol)
            payload = {**common, "artifact": decisions}
            self.check(task, payload)
            receipt = self.request("/artifact", payload)
            if receipt["accepted"]:
                replay = self.request("/artifact", payload)
                assert replay["duplicate"]
                self.request("/usage", {**common, "request_id": "model:1",
                                        "usage": {"input_tokens": 200, "cache_read_input_tokens": 800}})
            else:
                self.rejections.append(receipt)
        return TurnResult()

    def close(self):
        pass


@pytest.fixture
def harness(tmp_path, monkeypatch):
    from engine.trading import control

    monkeypatch.setenv("ATA_ACCESS_TOKEN", "offline-desk-fixture")
    monkeypatch.setenv("AI_TRADING_AUTOMATION_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(control, "load_state", lambda: {})
    class DeskFixtureHandler(_Handler):
        def do_POST(self):
            if self.path != "/fixture/desk":
                return super().do_POST()
            if not self._authorized():
                self._send(403, {})
                return
            data = _read_json(self)
            task = data["task"]
            if host.fixture_reply(task) is False:
                return
            body = {"cycle_id": data["cycle_id"], "task_id": task["task_id"], "attempt_id": task["attempt_id"]}
            ids = host.evidence(data["cycle_id"], task, body)
            self._send(200, output_for(task, ids))

    server = ThreadingHTTPServer(("127.0.0.1", 0), DeskFixtureHandler)
    url = f"http://127.0.0.1:{server.server_port}/api/desk"

    def request(path, body=None, *, code=200):
        req = Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", "X-ATA-Token": "offline-desk-fixture"})
        try:
            with urlopen(req, timeout=8) as response:
                assert response.status == code
                return json.load(response)
        except HTTPError as error:
            assert error.code == code, error.read()
            return json.load(error)

    desk = DeskService(root=tmp_path / "runtime" / "desk", snapshot_factory=frozen_snapshot,
                       bridge_factory=lambda *args, **kwargs: host)
    host = RoleHost(request, desk.rules_store.snapshot())
    server.desk_service = desk
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(desk=desk, host=host, request=request, url=url.removesuffix("/api/desk"))
    finally:
        desk.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def wait_for(request, cycle_id, statuses=("completed",), timeout=20):
    deadline = time.monotonic() + timeout
    while True:
        value = request(f"/status?cycle_id={cycle_id}")
        status = value["cycle"]["status"]
        if status in statuses:
            return value
        assert status in ("queued", "preparing", "running", "cancelling") and time.monotonic() < deadline, value
        time.sleep(0.03)


def start(harness, key="cyc-test", symbols=SYMBOLS, **options):
    return harness.request("/run", {"market": "hk", "symbols": symbols, "cycle_id": key,
                                    "output_language": "en", **options})


def test_two_symbols_preserve_both_debate_rounds_and_retry_only_missing_role(harness):
    missed = "debate:00005:bear:debate_round:2:0"
    seen = set()
    def skip_first(task):
        if task["task_id"] == missed and not seen:
            seen.add(missed)
            return True
        return False
    harness.host.fail = skip_first
    harness.host.request_followup = True
    read_checks = []
    research_checks = []

    def check_sources(task, payload):
        data = read_task(task)
        identity = {key: payload[key] for key in ("cycle_id", "task_id", "attempt_id")}
        if data["task"]["name"] == "research_note" and task["symbol"] == "00700":
            detail = harness.request("/read", {**identity, "id": "DATA:00700", "section": "quote"})
            assert list(detail["data"]) == ["quote"] and detail["data"]["quote"]["price"] == 100
            harness.request("/read", {**identity, "id": "DATA:00005", "section": "quote"}, code=404)
            if data["task"]["turn"] == "research":
                assert "portfolio" not in data and "mandate" not in data["cycle"]
                assert "rows" not in data["data"].get("bars", {})
                if data["task"]["role"] == "news_analyst":
                    valid_gap = payload["artifact"]
                    unsupported = dict(valid_gap, stance="bullish")
                    receipt = harness.request("/artifact", {**identity, "artifact": unsupported})
                    assert not receipt["accepted"]
                    assert any(error["code"] == "missing_research_basis" for error in receipt["errors"])
            research_checks.append(task["task_id"])
        if data["task"]["name"] != "debate_round" or data["task"]["round"] != 2 or task["symbol"] != "00700":
            return
        own = harness.request("/read", {**identity, "id": "DATA:00700"})
        assert own["data"]["quote"]["price"] == 100
        harness.request("/read", {**identity, "id": "DATA:00005"}, code=404)
        peer = next(row for row in data["upstream"] if row["name"] == "debate_round"
                    and row["role"] != data["task"]["role"])
        original = harness.request("/read", {**identity, "id": peer["artifact_id"]})["artifact"]
        assert original["thesis"] == peer["artifact"]["thesis"]
        assert original["data_version"] == data["cycle"]["data_version"]
        read_checks.append(task["task_id"])

    harness.host.check = check_sources
    initial = start(harness)
    assert initial["cycle"]["status"] == "queued"
    cid = initial["cycle_id"]
    status = wait_for(harness.request, cid)
    assert set(status["turns"]) == set(TURNS)
    assert status["usage"]["cache_hit_pct"] == 80
    assert not harness.host.rejections
    assert start(harness)["duplicate"]
    assert harness.request("/run", {"market": "hk", "symbols": ["00700"], "cycle_id": cid}, code=409)
    artifacts = harness.request("/artifacts?cycle_id=" + cid)["artifacts"]
    assert len({row["artifact_id"] for row in artifacts}) == len(artifacts)
    assert {(row["symbol"], row["role"], row["round"]) for row in artifacts if row["name"] == "debate_round"} == {
        (symbol, role, number) for symbol in SYMBOLS for role in ("bull", "bear") for number in (1, 2)}
    assert {row["symbol"] for row in artifacts if row["name"] == "trade_plan"} == set(SYMBOLS)
    assert len([row for row in artifacts if row["name"] == "research_note" and not row["revision"]]) == 8
    assert len([row for row in artifacts if row["name"] == "research_note" and row["revision"]]) == 2
    assert {row["id"] for row in status["tasks"] if row["attempts"] == 2} == {missed}
    assert len(read_checks) == 2
    assert len(research_checks) == 5
    risk_views = [task for task in harness.host.assignments if read_task(task)["task"]["name"] == "risk_view"]
    assert len(risk_views) == 3
    assert len({task["prompt"].split(',"task":', 1)[0] for task in risk_views}) == 1
    assert all(task["metadata"]["role"] in task["prompt"].split("\n\n角色要求\n", 1)[1] for task in risk_views)
    for row in artifacts:
        if row["name"] == "debate_round" and row["round"] == 2:
            peer = "bear" if row["role"] == "bull" else "bull"
            assert f"debate:{row['symbol']}:{peer}:debate_round:1:0" in row["input_artifact_ids"]
    report = harness.request("/report?cycle_id=" + cid)
    assert report["final_decision"]["decisions"] == [{"symbol": symbol, **WATCH} for symbol in SYMBOLS]


def test_rejected_artifact_never_enters_the_accepted_list(harness):
    count = 0
    def invalid_first(task, payload):
        nonlocal count
        if task["metadata"]["role"] == "final_manager":
            count += 1
            wrong_version = {**payload["artifact"], "data_version": "another cycle"}
            version = harness.request("/artifact", {**payload, "artifact": wrong_version})
            assert not version["accepted"]
            assert any(error["code"] == "data_version" for error in version["errors"])
            illegal = {**payload["artifact"], "decisions": [
                {**payload["artifact"]["decisions"][0], "action": "BUY", "target_weight": 0.99},
                payload["artifact"]["decisions"][1]]}
            veto = harness.request("/artifact", {**payload, "artifact": illegal})
            assert not veto["accepted"]
            assert any("hard veto" in error["message"] for error in veto["errors"])
            assert not any(row["name"] == "final_decision" for row in harness.desk.artifacts(payload["cycle_id"]))
    harness.host.check = invalid_first
    cid = start(harness)["cycle_id"]
    wait_for(harness.request, cid)
    assert count == 1
    assert len([row for row in harness.desk.artifacts(cid) if row["name"] == "final_decision"]) == 1


def test_lead_mode_and_single_debate_round_are_pinned_at_admission(harness):
    args = {"market": "hk", "symbols": ["00700"], "cycle_id": "cyc-single-round",
            "execution_mode": "lead_session", "debate_rounds": 1}
    result = harness.request("/run", args)
    assert result["cycle"]["execution_mode"] == "lead_session"
    assert result["cycle"]["debate_rounds"] == 1
    assert harness.request("/run", args)["duplicate"]
    harness.request("/run", {**args, "debate_rounds": 2}, code=409)
    harness.request("/run", {**args, "debate_rounds": True}, code=400)
    wait_for(harness.request, result["cycle_id"])
    artifacts = harness.desk.artifacts(result["cycle_id"])
    assert [row["round"] for row in artifacts if row["name"] == "debate_round"] == [1, 1]
    assert next(row["artifact"]["rounds_used"] for row in artifacts if row["name"] == "verdict") == 1


def test_cancel_fences_running_attempts_across_service_instances(harness):
    started, released = threading.Event(), threading.Event()
    pending = {}
    def hold(cycle_id, tasks, **kwargs):
        pending.update(cycle_id=cycle_id, task_id=tasks[0]["task_id"], attempt_id=tasks[0]["attempt_id"])
        started.set()
        assert released.wait(5)
        return TurnResult()
    harness.host.dispatch = hold
    try:
        cid = start(harness)["cycle_id"]
        assert started.wait(3)
        another = DeskService(root=harness.desk.store.root)
        assert another.cancel(cid)["cycle"]["status"] == "cancelling"
        harness.request("/artifact", {**pending, "artifact": {}}, code=409)
    finally:
        released.set()
    assert wait_for(harness.request, cid, ("cancelled",))["artifacts"] == []
    assert harness.request("/resume", {"cycle_id": cid})["cycle"]["status"] == "cancelled"


def test_two_independent_services_share_the_same_admission(harness):
    entered, released = threading.Event(), threading.Event()
    collects = []

    def slow_snapshot(state, *args):
        collects.append(state["cycle_id"])
        entered.set()
        assert released.wait(5)
        return frozen_snapshot(state)

    harness.desk._snapshot_factory = slow_snapshot
    other = DeskService(root=harness.desk.store.root, snapshot_factory=slow_snapshot,
                        bridge_factory=lambda *args, **kwargs: harness.host)
    key = "cyc-concurrent-request"
    try:
        with ThreadPoolExecutor(max_workers=2) as threads:
            posts = [threads.submit(desk.start_cycle, market="hk", symbols=SYMBOLS,
                                    output_language="en", cycle_id=key)
                     for desk in (harness.desk, other)]
            results = [post.result(timeout=3) for post in posts]
        assert sum(bool(row.get("duplicate")) for row in results) == 1
        assert entered.wait(2) and collects == [key]
        assert harness.request(f"/status?cycle_id={key}")["cycle"]["status"] == "preparing"
        from engine.trading.decision_execution import submit_decisions

        with pytest.raises(ValueError, match="analysis-only"):
            submit_decisions("hk", [], idempotency_key=key)
    finally:
        released.set()
    try:
        wait_for(harness.request, key)
    finally:
        other.close()


def test_resume_keeps_all_completed_tasks_and_frozen_rule_version(harness):
    missed = "debate:00005:bear:debate_round:2:0"
    harness.host.fail = lambda task: task["task_id"] == missed
    cid = start(harness)["cycle_id"]
    failed = wait_for(harness.request, cid, ("escalated",))
    accepted = {row["id"] for row in failed["tasks"] if row["status"] == "done"}
    with harness.desk._lock:
        worker = harness.desk._threads.get(cid)
    if worker:
        worker.join(2)
    before = len(harness.host.assignments)
    harness.host.fail = lambda _task: False
    harness.request("/resume", {"cycle_id": cid})
    completed = wait_for(harness.request, cid)
    assert completed["cycle"]["rules_version"] == failed["cycle"]["rules_version"]
    assert not accepted.intersection(task["task_id"] for task in harness.host.assignments[before:])


def test_scheduler_client_uses_the_same_api_and_reuses_the_scheduled_cycle(harness, monkeypatch):
    from engine.desk.runner import create_runner

    monkeypatch.setenv("INVESTMENT_ENGINE_URL", harness.url)
    monkeypatch.setenv("DESK_CYCLE_TIMEOUT", "20")
    runner = create_runner()
    context = {"symbols": SYMBOLS, "label": "fixture schedule", "scheduled_at": "fixture-slot"}
    initial = runner("hk", "intraday", context)
    assert initial["status"] == "generated"
    before = len(harness.host.assignments)
    replay = runner("hk", "intraday", context)
    assert replay["desk_cycle_id"] == initial["desk_cycle_id"]
    assert replay["decisions"] == initial["decisions"]
    assert len(harness.host.assignments) == before


def test_blocked_security_is_reported_and_other_security_continues(harness):
    harness.host.blocked_symbol = SYMBOLS[1]
    collect_evidence = harness.host.evidence

    def with_missing_optional_source(cycle_id, task, common):
        if task["metadata"]["role"] == "fundamentals_analyst":
            return [f"EV-DATA-{task['symbol']}-QUOTE"]
        return collect_evidence(cycle_id, task, common)

    def disclose_optional_gap(task, payload):
        if task["metadata"]["role"] == "fundamentals_analyst":
            payload["artifact"]["gaps"] = ["Historical valuation feed unavailable"]

    harness.host.evidence = with_missing_optional_source
    harness.host.check = disclose_optional_gap
    cid = start(harness)["cycle_id"]
    finished = wait_for(harness.request, cid)
    assert finished["cycle"]["blocked_symbols"] == [SYMBOLS[1]]
    report = harness.request("/report?cycle_id=" + cid)
    assert [row["symbol"] for row in report["final_decision"]["decisions"]] == [SYMBOLS[0]]
    assert any(row["code"] == "research_gap" for row in report["data_quality"])


@pytest.fixture
def sdk_bridge(harness, tmp_path, monkeypatch):
    from engine.desk.rules import RuleStore

    app_dir = APP_ROOT / "app"
    if not resolve_node() or not resolve_dsh(app_dir):
        pytest.skip("DSH runtime unavailable")
    root = tmp_path / "rules"
    shutil.copytree(harness.desk.rules_store.root, root)
    file = root / "policy.yaml"
    policy = yaml.safe_load(file.read_text(encoding="utf-8"))
    policy["models"]["default"] = {"provider": "desk-offline", "model": "fixture", "reasoning": "high"}
    policy["limits"]["turn_timeout_seconds"] = 20
    file.write_text(yaml.safe_dump(policy, allow_unicode=True), encoding="utf-8")
    harness.desk.rules_store = RuleStore(root)
    bridge = DeskBridge(harness.desk.rules_store.snapshot(), engine_url=harness.url, token="offline-desk-fixture",
                        market="hk", app_dir=app_dir)
    bridge.ensure_ready()
    patch = bridge.home / "profiles/investment-desk/cordis.patch.yml"
    patch.write_text(
        "- id: llm-deepseek\n  disabled: true\n"
        "- id: llm-deepseek-account\n  disabled: true\n"
        "- id: investment-research-search\n  disabled: true\n"
        "- insert:\n    - id: desk-offline-provider\n"
        "      name: '@ai-trading-automation/dsh-investment-desk/test/offline-provider.mjs'\n",
        encoding="utf-8",
    )
    harness.desk._bridge_factory = lambda *args, **kwargs: bridge
    return bridge


@pytest.mark.parametrize("mode", ["task_sessions", "lead_session"])
def test_real_dsh_role_host_runs_a_two_symbol_offline_cycle(harness, sdk_bridge, monkeypatch, mode):
    monkeypatch.setenv("ATA_DESK_FIXTURE_EXERCISE_TOOLS", "1")
    cid = start(harness, "cyc-dsh-local-sdk", execution_mode=mode)["cycle_id"]
    finished = wait_for(harness.request, cid, ("completed", "failed", "escalated"), timeout=55)
    assert finished["cycle"]["status"] == "completed", finished["errors"]
    assert len(finished["tasks"]) == 29 and all(row["attempts"] == 1 for row in finished["tasks"])
    assert finished["usage"]["by_channel"]["model"]["requests"] == 38
    assert finished["usage"]["by_channel"]["search"]["requests"] == 2, harness.desk.events(cid)[0][-15:]
    assert finished["usage"]["native_searches_reported"] == 2
    assert finished["usage"]["cache_hit_pct"] == 70
    assert len([row for row in harness.desk.artifacts(cid) if row["name"] == "debate_round"]) == 8
    assert len([row for row in harness.desk.evidence(cid) if row["kind"] == "search_excerpt"]) == 1
    events, _ = harness.desk.events(cid)
    assert sum(row["type"] == "host_started" for row in events) == 1
    diagnostics = [row for row in events if row["type"] == "task_tools"]
    assert {row["task_id"] for row in diagnostics if row["nudged"]} == {
        "plan:_:lead:cycle_plan:0:0", "final:_:final_manager:final_decision:0:0",
    }
    searches = {row["task_id"].split(":")[1]: [(item["outcome"], item["metered"]) for item in row["searches"]]
                for row in diagnostics if row["searches"]}
    assert searches == {"00700": [("found", True), ("failed", False)], "00005": [("empty", True)]}
    if mode == "lead_session":
        sessions = {row["task_id"]: row["session_id"] for row in events if row["type"] == "task_session"}
        lead = {session for task, session in sessions.items()
                if any(name in task for name in (":cycle_plan:", ":review_note:", ":verdict:", ":final_decision:"))}
        assert len(lead) == 1
        debates = {sessions[f"debate:{symbol}:{side}:debate_round:1:0"] for symbol in SYMBOLS for side in ("bull", "bear")}
        assert len(debates) == 4 and not debates.intersection(lead)
        commits = {row["task_id"]: datetime.fromisoformat(row["at"]) for row in events if row["type"] == "artifact_committed"}
        starts = {row["task_id"]: datetime.fromisoformat(row["at"]) for row in events if row["type"] == "task_started"}
        for symbol in SYMBOLS:
            last_reply = max(commits[f"debate:{symbol}:{side}:debate_round:2:0"] for side in ("bull", "bear"))
            verdict = starts[f"debate:{symbol}:researcher:verdict:0:0"]
            assert 0 <= (verdict - last_reply).total_seconds() < 5
            for side in ("bull", "bear"):
                assert sessions[f"debate:{symbol}:{side}:debate_round:1:0"] == sessions[f"debate:{symbol}:{side}:debate_round:2:0"]
    assert sdk_bridge._process is None


def test_serial_lead_delegates_material_gaps_and_allocation_changes(harness):
    harness.host.request_followup = True

    def propose_allocation(task, payload):
        spec = read_task(task)["task"]
        if spec["name"] == "portfolio_draft":
            proposal = payload["artifact"]
            proposal["decisions"][0].update(action="BUY", target_weight=0.05)
            proposal.update(cash_pct=0.95, turnover_pct=0.05)
        elif spec["name"] == "risk_review":
            assert any(row["name"] == "risk_view" for row in read_task(task)["upstream"])
            original = payload["artifact"]
            oversized = {**original,
                         "decisions": [{**original["decisions"][0], "action": "BUY", "target_weight": 0.08}],
                         "constraints": [{**original["constraints"][0], "allowed_actions": ["BUY", "WATCH"],
                                          "max_target_weight": 0.08}],
                         "hard_vetoes": []}
            receipt = harness.request("/artifact", {**payload, "artifact": oversized})
            assert any("exceeds the independently reviewed proposal" in row["message"] for row in receipt["errors"])

    harness.host.check = propose_allocation
    cid = start(harness, "cyc-serial-triggers", symbols=["00700"], execution_mode="serial_lead")["cycle_id"]
    status = wait_for(harness.request, cid)
    assert status["cycle"]["debate_rounds"] == 0
    assert len(status["tasks"]) == 10
    events, _ = harness.desk.events(cid)
    assert sum(event["type"] == "independent_risk_queued" for event in events) == 1
    specialist = [task for task in harness.host.assignments if task["session_key"] is None]
    assert {read_task(task)["task"]["role"] for task in specialist} == {"technical_analyst", "risk_conservative"}
    assert any(row["role"] == "technical_analyst" and row["revision"] == 1 and row["turn"] == "review"
               for row in harness.desk.artifacts(cid))
    report = harness.request("/report?cycle_id=" + cid)
    assert report["final_decision"]["decisions"][0]["action"] == "WATCH"
    assert report["snapshot_facts"][0]["quote"]["price"] == 100
    assert [row["role"] for row in report["independent_reviews"]] == ["risk_conservative"]


def test_desk_buy_report_carries_the_limit_from_accepted_risk(harness):
    def set_buy(task, payload):
        name = read_task(task)["task"]["name"]
        artifact = payload["artifact"]
        if name == "portfolio_draft":
            artifact.update(cash_pct=0.95, turnover_pct=0.05)
        elif name == "risk_review":
            artifact["hard_vetoes"] = []
            artifact["constraints"][0].update(allowed_actions=["BUY"], max_target_weight=0.05, max_buy_price=0)
        if name not in {"portfolio_draft", "risk_review", "final_decision"}:
            return
        artifact["decisions"][0].update(action="BUY", target_weight=0.05)
        if name == "risk_review":
            rejected = harness.request("/artifact", payload)
            assert any("max_buy_price" in error["message"] for error in rejected["errors"])
            artifact["constraints"][0]["max_buy_price"] = 100
        if name == "final_decision":
            artifact["decisions"][0]["max_buy_price"] = 101
            rejected = harness.request("/artifact", payload)
            assert any(error["path"] == "decisions/0/max_buy_price" for error in rejected["errors"])
            del artifact["decisions"][0]["max_buy_price"]

    harness.host.check = set_buy
    cid = start(harness, "cyc-desk-buy-limit", symbols=["00700"], execution_mode="serial_lead")["cycle_id"]
    status = wait_for(harness.request, cid)
    assert status["cycle"]["status"] == "completed", status["errors"]
    report = harness.request("/report?cycle_id=" + cid)
    decision, = report["final_decision"]["decisions"]
    assert decision["action"] == "BUY" and decision["max_buy_price"] == 100
    accepted = next(row["artifact"] for row in harness.desk.artifacts(cid) if row["name"] == "final_decision")
    assert "max_buy_price" not in accepted["decisions"][0]


@pytest.mark.parametrize("server_mode", [False, True], ids=["default", "server"])
def test_real_dsh_serial_lead_keeps_one_session_without_delegation(harness, sdk_bridge, monkeypatch, server_mode):
    if server_mode:
        monkeypatch.setenv("ATA_SERVER_MODE", "1")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-fixture-key")
    monkeypatch.setenv("ATA_DESK_FIXTURE_SERIAL_SEARCH", "1")
    cid = start(harness, "cyc-dsh-serial", symbols=["00700"], execution_mode="serial_lead")["cycle_id"]
    status = wait_for(harness.request, cid, ("completed", "failed", "escalated"), timeout=55)
    assert status["cycle"]["status"] == "completed", status["errors"]
    events, _ = harness.desk.events(cid)
    assert not any(event["type"] == "independent_risk_queued" for event in events)
    sessions = [event["session_id"] for event in events if event["type"] == "task_session"]
    assert len(sessions) == 8 and len(set(sessions)) == 1
    assert status["usage"]["by_channel"]["search"]["requests"] == 1
    assert all(row["attempts"] == 1 for row in status["tasks"])


def test_serial_lead_cannot_introduce_an_allocation_without_independent_review(harness):
    errors = []

    def bypass_portfolio_proposal(task, payload):
        if read_task(task)["task"]["name"] != "risk_review":
            return
        original = payload["artifact"]
        invalid = {**original,
                   "decisions": [{**original["decisions"][0], "action": "BUY", "target_weight": 0.05}],
                   "constraints": [{**original["constraints"][0], "allowed_actions": ["BUY", "WATCH"],
                                    "max_target_weight": 0.05}],
                   "hard_vetoes": []}
        receipt = harness.request("/artifact", {**payload, "artifact": invalid})
        assert not receipt["accepted"]
        errors.extend(row["message"] for row in receipt["errors"])

    harness.host.check = bypass_portfolio_proposal
    cid = start(harness, "cyc-serial-bypass", symbols=["00700"], execution_mode="serial_lead")["cycle_id"]
    wait_for(harness.request, cid)
    assert "allocation changes require an accepted independent risk view" in errors


def test_dsh_host_crash_retries_only_unfinished_tasks(harness, sdk_bridge):
    killed = threading.Event()
    lost = "research:00700:news_analyst:research_note:0:0"

    def crash_once(task):
        if task["task_id"] == lost and not killed.is_set():
            killed.set()
            sdk_bridge._process.kill()
            return False

    harness.host.fixture_reply = crash_once
    cid = start(harness, "cyc-dsh-crash", ["00700"], execution_mode="lead_session")["cycle_id"]
    finished = wait_for(harness.request, cid, ("completed", "failed", "escalated"), timeout=55)
    assert finished["cycle"]["status"] == "completed", finished["errors"]
    assert killed.is_set()
    tasks = {row["id"]: row for row in finished["tasks"]}
    assert tasks[lost]["attempts"] == 2
    assert tasks["plan:_:lead:cycle_plan:0:0"]["attempts"] == 1
    events, _ = harness.desk.events(cid)
    assert sum(row["type"] == "host_started" for row in events) == 2
    settled = set()
    for row in events:
        if row["type"] == "artifact_committed":
            settled.add(row["task_id"])
        if row["type"] == "task_started":
            assert row["task_id"] not in settled


def test_cancel_reaps_the_running_dsh_host(harness, sdk_bridge):
    entered = threading.Event()
    release = threading.Event()

    def pause(_task):
        entered.set()
        release.wait(10)
        return False

    harness.host.fixture_reply = pause
    cid = start(harness, "cyc-dsh-cancel", ["00700"])["cycle_id"]
    try:
        assert entered.wait(12)
        process = sdk_bridge._process
        harness.request("/cancel", {"cycle_id": cid})
        wait_for(harness.request, cid, ("cancelled",), timeout=15)
        assert process.poll() is not None
        assert not harness.desk.artifacts(cid)
    finally:
        release.set()


def test_explicit_desktop_test_credentials_fail_before_dispatch_when_missing(harness, sdk_bridge, monkeypatch):
    monkeypatch.setenv("ATA_DESK_CREDENTIAL_SOURCE", "environment")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    cid = start(harness, "cyc-dsh-missing-env", ["00700"])["cycle_id"]
    failed = wait_for(harness.request, cid, ("failed",))
    assert "DEEPSEEK_API_KEY is missing" in failed["errors"][0]["error"]
    assert not failed["usage"]["requests"]
    assert sdk_bridge._process is None
