"""Desk rules, artifacts and gates: the declarative layer must stay closed and testable."""
from __future__ import annotations

import pytest

from engine.desk import artifacts as artifacts_mod
from engine.desk import gates as gates_mod
from engine.desk import protocol
from engine.desk.briefs import REQUIRED_ELEMENTS, child_brief
from engine.desk.rules import RulesInvalid, load_rules


@pytest.fixture(scope="module")
def rules():
    return load_rules()


def test_rules_package_is_closed(rules):
    turns = protocol.resolve(rules)
    assert [turn.index for turn in turns] == list(range(8))
    assert turns[0].artifact == "cycle_plan"
    assert turns[-1].artifact == "final_decision"
    research = next(turn for turn in turns if turn.id == "research")
    assert {child.role for child in research.children} == {
        "technical_analyst", "fundamentals_analyst", "news_analyst", "sentiment_analyst"}
    assert rules.teams["debate"]["mechanism"] == "agent_team"
    assert rules.teams["risk_panel"]["members"] == [
        "risk_aggressive", "risk_conservative", "risk_neutral", "risk_manager"]


def test_rules_version_changes_with_content(tmp_path, rules):
    target = tmp_path / "rules"
    import shutil
    shutil.copytree(rules.root, target)
    copied = load_rules(target)
    assert copied.version == rules.version
    path = target / "gates" / "evidence.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    assert load_rules(target).version != rules.version


def test_broken_reference_is_rejected(tmp_path, rules):
    import shutil
    shutil.copytree(rules.root, tmp_path / "rules")
    desk = tmp_path / "rules" / "desk.yaml"
    desk.write_text(desk.read_text(encoding="utf-8").replace(
        "role: lead\n    prompt: prompts/plan.md", "role: nobody\n    prompt: prompts/plan.md"), encoding="utf-8")
    with pytest.raises(RulesInvalid):
        load_rules(tmp_path / "rules")


def _registry():
    rows = []
    index = 1
    for category, count in {"price_action": 3, "risk": 3, "financials": 4}.items():
        for _ in range(count):
            rows.append({"id": f"EV-{index:03d}", "category": category, "as_of": "2026-11-27",
                         "title": "t", "source": "s", "claim": "c"})
            index += 1
    return artifacts_mod.EvidenceRegistry(rows)


def _note(evidence_ids):
    return {
        "symbol": "00700", "market": "hk", "as_of": "2026-11-27", "role": "technical_analyst",
        "stance": "bullish", "confidence": 0.55, "summary": "结论：偏多；存在缺口：新闻时效。",
        "facts": [{"claim": f"f{i}", "value": i, "source": "market_snapshot", "as_of": "2026-11-27",
                   "evidence_id": evidence_ids[0]} for i in range(3)],
        "counter_evidence": ["跌破支撑转空"], "gaps": ["新闻时效"],
        "evidence_ids": evidence_ids,
    }


def test_artifact_validation_and_gates(rules):
    registry = _registry()
    cycle = {"market": "hk", "as_of": "2026-11-28"}
    good = _note([f"EV-{index:03d}" for index in range(1, 7)])
    report = artifacts_mod.validate("research_note", good, rules, cycle=cycle,
                                    role_rule=rules.roles["technical_analyst"], registry=registry)
    assert report.ok, report.errors
    results = gates_mod.run(["evidence", "freshness"], rules, artifact=good,
                            artifact_name="research_note", role_rule=rules.roles["technical_analyst"],
                            cycle=cycle, registry=registry)
    assert all(result.passed for result in results), [row.to_dict() for row in results]

    bad = _note(["EV-999"])
    report = artifacts_mod.validate("research_note", bad, rules, cycle=cycle,
                                    role_rule=rules.roles["technical_analyst"], registry=registry)
    assert not report.ok
    assert {row["code"] for row in report.errors} >= {"evidence_ids_registered"}


def test_future_as_of_is_blocked(rules):
    registry = _registry()
    note = _note([f"EV-{index:03d}" for index in range(1, 7)])
    note["as_of"] = "2027-01-01"
    report = artifacts_mod.validate("research_note", note, rules, cycle={"as_of": "2026-11-28"},
                                    role_rule=rules.roles["technical_analyst"], registry=registry)
    assert not report.ok
    assert any(row["code"] == "as_of_future" for row in report.errors)


def test_child_brief_carries_six_elements(rules):
    text = child_brief(rules.roles["news_analyst"], {"market": "hk"}, evidence_ids=["EV-001"])
    for element in REQUIRED_ELEMENTS:
        assert element in text

def test_artifact_contract_exposes_required_fields_and_evidence_minimum():
    from engine.desk.service import DeskService

    service = DeskService()
    plan = service.contract("cycle_plan")
    assert "roles" in plan["required"]
    assert "decision_question" in plan["fields"]
    assert plan["additionalProperties"] is False

    final = service.contract("final_decision", "final_manager")
    assert final["evidence_min"]["categories"]["decision"] == 4
    assert final["role"] == "final_manager"
