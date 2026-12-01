"""Validation shared by every desk artifact submission."""
from __future__ import annotations

from . import artifacts, decision_checks, gates, protocol
from .data import market_datetime


def validate_submission(rules, state, snapshot, task, artifact, evidence, accepted):
    role_rule = dict(rules.role(task["role"]))
    name = task["name"]
    if name != role_rule.get("artifact"):
        role_rule["evidence_min"] = {}
    scoped_evidence = [
        row for row in evidence
        if task["symbol"] is None or row.get("symbol") in (None, task["symbol"])
    ]
    registry = artifacts.EvidenceRegistry(scoped_evidence)
    report = artifacts.validate(name, artifact, rules, cycle=state, role_rule=role_rule, registry=registry)
    focused = name == "research_note" and (
        "snapshot_sections" in role_rule or state.get("execution_mode") == "serial_lead")
    disclosed_gap = (name == "research_note" and not focused and artifact.get("gaps")
                     and _optional_source_gap(task, snapshot, scoped_evidence))
    if disclosed_gap:
        soft = {"evidence_minimum", "category_minimum"}
        warnings = [row for row in report.errors if row["code"] in soft]
        report.warnings.extend(warnings)
        report.errors = [row for row in report.errors if row["code"] not in soft]
        report.ok = not report.errors
    if not report.ok:
        return report, []

    identity = {"role": task["role"], "turn": task["turn"], "market": state["market"]}
    if task["symbol"]:
        identity["symbol"] = task["symbol"]
    if name == "debate_round":
        identity.update({"round": task["round"], "side": task["role"]})
    if name == "verdict":
        debate = rules.teams["debate"]
        identity["rounds_used"] = int(debate["rounds"])
    for key, value in identity.items():
        if artifact.get(key) != value and (key in artifact or key != "turn"):
            report.add("task_identity", f"{key} must match the assigned task", path=key)
    if task["symbol"] and "symbol" not in artifact:
        report.add("task_identity", "symbol is required for a security task", path="symbol")
    if name == "verdict" and "rounds_used" not in artifact:
        report.add("task_identity", "rounds_used is required for the verdict", path="rounds_used")
    if artifact.get("data_version") != state["data_version"]:
        report.add("data_version", "data_version does not match this cycle", path="data_version")
    cutoff = market_datetime(state["cutoff_at"], state["market"])
    if "as_of" in artifact:
        as_of = market_datetime(artifact["as_of"], state["market"])
        if as_of is None or as_of > cutoff:
            report.add("invalid_date", "as_of must be a valid time within the cycle cutoff", path="as_of")
    if focused and not artifact["facts"] and (artifact["stance"] != "unknown" or not artifact.get("gaps")):
        report.add("missing_research_basis", "Provide a cited fact or disclose a specific gap with unknown stance",
                   path="facts")
    for index, fact in enumerate(artifact.get("facts") or []):
        if "as_of" in fact:
            observed = market_datetime(fact["as_of"], state["market"])
            if observed is None or observed > cutoff:
                report.add("invalid_date", "fact as_of misses the cutoff", path=f"facts/{index}/as_of")
    for key in ("evidence_ids", "constraints", "hard_vetoes", "decisions"):
        rows = artifact.get(key, []) if key != "evidence_ids" else [artifact]
        for index, row in enumerate(rows):
            for evidence_id in row.get("evidence_ids") or []:
                cited = registry.get(evidence_id)
                if cited is None or (row.get("symbol") and cited.get("symbol") not in (None, row["symbol"])):
                    report.add("evidence_scope", f"evidence {evidence_id} is outside the task or symbol",
                               path=f"{key}/{index}")
                elif cited.get("published_at"):
                    published = market_datetime(cited["published_at"], state["market"])
                    if published is None or published > cutoff:
                        report.add("evidence_time", f"evidence {evidence_id} misses the cutoff",
                                   path=f"{key}/{index}")
    if not report.ok:
        return report, []

    symbols, mandate = state["research_symbols"], state["mandate"]
    failures = []
    if name == "cycle_plan":
        roles = {child.role for stage in protocol.resolve(rules) if stage.id == "research" for child in stage.children}
        if artifact["symbols"] != symbols or set(artifact["roles"]) != roles or len(artifact["roles"]) != len(roles):
            failures.append("plan must cover the assigned symbols and all required research roles")
    if name == "review_note":
        roles = {child.role for stage in protocol.resolve(rules) if stage.id == "research" for child in stage.children}
        followups = artifact["followups"]
        requested = {row["role"] for row in followups}
        if not requested <= roles or len(requested) != len(followups):
            failures.append("followups require a unique assigned research role and a question")
        maximum = rules.limits.get("max_followups_per_role", 2)
        if followups and (artifact["verdict"] != "followup_needed" or len(followups) > maximum):
            failures.append(f"followup_needed can request up to {maximum} specific followups")
        if artifact["verdict"] == "followup_needed" and not followups:
            failures.append("followup_needed requires a question for an assigned research role")
        if artifact["verdict"] == "blocked" and not (artifact.get("gaps") or artifact["conflicts"]):
            failures.append("blocked review requires a specific data gap or conflict")
    if name == "trade_plan":
        failures.extend(decision_checks.check_trade(artifact, snapshot, mandate))
    if name in ("portfolio_draft", "risk_review", "final_decision"):
        failures.extend(decision_checks.check_decisions(artifact, symbols, snapshot, mandate))
    if name == "risk_review":
        failures.extend(decision_checks.check_risk(artifact, symbols))
    if state.get("execution_mode") == "serial_lead" and name in ("risk_review", "final_decision"):
        failures.extend(decision_checks.check_reviewed_allocation(artifact["decisions"], accepted))
    if name == "final_decision":
        risk = next((row["artifact"] for row in accepted if row["name"] == "risk_review"), None)
        failures.extend(decision_checks.enforce_risk(artifact, risk) if risk else ["accepted risk review is required"])
    for failure in failures:
        report.add("research_constraint", failure)

    turn = next(stage for stage in protocol.resolve(rules) if stage.id == task["turn"])
    # Numeric and consistency checks above use the typed snapshot and the
    # accepted risk artifact. The other configured gates still apply here.
    handled = {"numeric", "consistency"}
    if disclosed_gap:
        handled.add("evidence")
    configured = [gate for gate in turn.gates if gate not in handled]
    gate_rows = gates.run(configured, rules, artifact=artifact, artifact_name=name, role_rule=role_rule,
                          cycle=state, registry=registry, mandate=mandate)
    for row in gates.blocking(gate_rows):
        report.add(row.id, row.message)
    return report, [row.to_dict() for row in gate_rows]


def _optional_source_gap(task, snapshot, evidence):
    role = task["role"]
    symbol = task["symbol"]
    if role == "fundamentals_analyst":
        data = snapshot["symbols"].get(symbol, {})
        return data.get("fundamentals", {}).get("status") != "ok" or data.get("quote", {}).get("pe") is None
    if role in ("news_analyst", "sentiment_analyst"):
        return not any(row["kind"] == "search_excerpt" for row in evidence)
    return False
