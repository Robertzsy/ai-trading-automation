"""Deterministic dispatch of the durable task graph."""
from __future__ import annotations

import json
import time
from uuid import uuid4

from .briefs import child_brief
from .store import Conflict

_INSTRUCTIONS = {
    "cycle_plan": "为全部指定标的提出研究重点、关键问题和对应角色的简报。symbols 和 roles 保持与任务资料一致。",
    "research_note": "完成你的研究视角。区分可核验事实、推导、待验证假设。每条 facts 写明证据 id、数据日期、口径和单位。",
    "review_note": "审阅同一标的的四类研究，核对数据冲突与反方证据。需要补查时，followups 提交 role 和具体 question。",
    "debate_round": "给出你负责方向的最强论证及失效条件。第二轮必须针对上游中对方首轮的具体论点反驳。",
    "verdict": "综合该标的所有已登记辩论和研究。说明关键分歧、风险与结论，rounds_used 填实际已完成的轮数。",
    "trade_plan": "以冻结报价为唯一价格基准。EV=p*(目标价/基准价-1)+(1-p)*(止损价/基准价-1)。分别核算20和60日。"
                  "downside_20d=止损价/基准价-1。权重填0至1的小数，WATCH 或 HOLD 保持现有权重。",
    "portfolio_draft": "统筹个股判断、现有仓位和现金。决策覆盖全部研究标的，现金和换手按完整组合计算，权重和现金比例使用0至1。",
    "risk_view": "从指定的风控视角评估组合及各标的，区分硬限制、可以通过仓位管理的风险和普通不确定性。",
    "risk_review": "综合三份风控意见。constraints 按标的列允许动作、权重上下限、理由和证据。"
                   "硬否决用 hard_vetoes 逐条写 symbol、blocked_actions、reason 和 evidence_ids。decisions 必须满足这些约束。",
    "final_decision": "依据已接受的风控约束形成清单，每只研究标的一项。硬否决、允许动作和权重上下限对最终清单强制生效。",
}

_ARTIFACT_IDENTITY = {"market", "as_of", "data_version", "role", "turn", "symbol", "side", "round"}
_EVIDENCE_FIELDS = {"id", "symbol", "category", "title", "claim", "source", "source_ids", "as_of", "published_at", "url"}
_LEAD_ARTIFACTS = {"cycle_plan", "review_note", "verdict", "final_decision"}


def _upstream_material(row):
    return {**{key: row[key] for key in ("artifact_id", "name", "symbol", "role", "round", "revision")},
            "artifact": {key: value for key, value in row["artifact"].items() if key not in _ARTIFACT_IDENTITY}}


def _security_inputs(packet):
    # Keep the live quote and the last daily bar separate, including differing volumes.
    bars = packet.get("bars") or {}
    daily = {key: value for key, value in bars.items() if key != "rows"}
    rows = bars.get("rows") or []
    if rows:
        daily["last_bar"] = rows[-1]
    return {"quote": packet.get("quote"), "indicators": packet.get("indicators"), "bars": daily}


class Driver:
    def __init__(self, service, cycle_id, owner, rules, skills, bridge, deadline, stopped):
        self.service = service
        self.store = service.store
        self.cycle_id = cycle_id
        self.owner = owner
        self.rules = rules
        self.skills = skills
        self.bridge = bridge
        self.deadline = deadline
        self.stopped = stopped
        self.width = max(1, min(8, int(rules.limits.get("max_children_per_turn", 4))))
        self.attempt_limit = max(1, int(rules.desk.get("retry", {}).get("turn_max_attempts", 2)))

    def run(self):
        while not self.stopped():
            if time.monotonic() >= self.deadline:
                raise TimeoutError("analysis cycle deadline expired")
            state, tasks = self._reserve()
            if not tasks:
                return
            bundle = self._bundle(state, tasks)
            timeout = min(self.deadline - time.monotonic(), float(self.rules.limits.get("turn_timeout_seconds", 900)))
            if timeout <= 0:
                raise TimeoutError("analysis cycle deadline expired before dispatch")
            result = self.bridge.dispatch(self.cycle_id, bundle, timeout=timeout, stopped=self.stopped)
            if self.stopped():
                raise InterruptedError()
            self._settle(tasks, result)
        raise InterruptedError()

    def _reserve(self):
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, self.cycle_id)
            if row["status"] != "running" or row["owner"] != self.owner:
                raise InterruptedError()
            state = self.store.state(row)
            tasks = self.store.task_rows(db, self.cycle_id)
            if not state["research_symbols"]:
                raise Conflict("no security has sufficient data after review")
            done = {task["id"] for task in tasks if task["status"] in ("done", "skipped")}
            if len(tasks) == len(done):
                return state, []
            ready = [task for task in tasks if task["status"] == "pending"
                     and all(key in done for key in task["dependencies"])]
            if state.get("execution_mode") == "lead_session":
                lead = next((task["id"] for task in ready if task["name"] in _LEAD_ARTIFACTS), None)
                ready = [task for task in ready if task["name"] not in _LEAD_ARTIFACTS or task["id"] == lead]
            ready = ready[:self.width]
            if not ready:
                failed = [task["id"] for task in tasks if task["status"] == "failed"]
                raise Conflict("required tasks failed: " + ", ".join(failed) if failed else "no runnable desk tasks")
            for task in ready:
                task["attempt_id"] = uuid4().hex
                db.execute("UPDATE tasks SET status = 'running', attempt_id = ?, attempts = attempts + 1, error = NULL"
                           " WHERE cycle_id = ? AND id = ?", (task["attempt_id"], self.cycle_id, task["id"]))
                self.store.event(db, self.cycle_id, "task_started", task_id=task["id"], turn=task["turn"],
                                 symbol=task["symbol"], role=task["role"], attempt=task["attempts"] + 1,
                                 attempt_id=task["attempt_id"])
            return state, ready

    def _bundle(self, state, tasks):
        with self.store.transaction() as db:
            snapshot = self.store.snapshot(db, self.cycle_id)
            known = self.store.evidence_rows(db, self.cycle_id)
            accepted = {row["artifact_id"]: row for row in self.store.artifact_rows(db, self.cycle_id)}
        return [self._worker_task(state, task, snapshot, known, accepted) for task in tasks]

    def _worker_task(self, state, task, snapshot, known, accepted):
        name, symbol, role = task["name"], task["symbol"], task["role"]
        evidence = [{key: value for key, value in row.items() if key in _EVIDENCE_FIELDS and value is not None}
                    for row in known if not symbol or row.get("symbol") in (None, symbol)]
        dependencies = [_upstream_material(accepted[key]) for key in task["dependencies"]]
        role_rule = dict(self.rules.role(role), artifact=name)
        scope = {"market": state["market"], "as_of": state["as_of"], "cutoff_at": state["cutoff_at"],
                 "symbols": state["research_symbols"], "blocked_symbols": state["blocked_symbols"],
                 "mandate": state["mandate"], "data_version": state["data_version"]}
        inputs = {"cycle": scope, "portfolio": snapshot.get("portfolio"), "data_quality": state.get("data_quality", [])}
        visible_symbols = [symbol] if symbol else state["research_symbols"]
        inputs["data_ids"] = [f"DATA:{code}" for code in visible_symbols]
        if symbol:
            packet = snapshot["symbols"][symbol]
            inputs["data"] = packet if name in {"research_note", "review_note"} else _security_inputs(packet)
        elif name in {"portfolio_draft", "risk_view", "risk_review", "final_decision"}:
            inputs["quotes"] = {code: snapshot["symbols"][code].get("quote") for code in visible_symbols}
        inputs.update({"evidence": evidence, "upstream": dependencies,
                       "task": {key: task[key] for key in ("turn", "role", "name", "symbol", "round", "question")}})
        if name == "cycle_plan":
            inputs["research_roles"] = [row["id"] for row in self.rules.roles.values() if row.get("group") == "research"]
        if name == "verdict":
            inputs["rounds_used"] = int(self.rules.teams["debate"]["rounds"])
        prior_error = task.get("error")
        if prior_error:
            inputs["previous_rejection"] = prior_error
        prompt = child_brief(role_rule, scope, extra=_INSTRUCTIONS[name])
        if name == "risk_review":
            # The structured constraints are authoritative even if a legacy
            # skill has a prose suggestion about exposure or direction.
            prompt += "\n风险裁决必须服从授权书、证据和硬限制。允许对正预期收益标的禁止增加敞口。"
        skill = self.skills.get(role, "")
        if skill:
            prompt += "\n\n角色技能参考（按本任务的提交接口、时间边界和输入执行）\n" + skill
        prompt += "\n\n按本轮的任务身份、授权书和已接受的风险裁决完成此工件。"
        prompt += "可用 desk_read 按证据、上游工件或冻结数据 ID 读取原文。"
        if symbol and role_rule.get("search_budget", 0):
            prompt += "可用 desk_search 补查公开资料，区分检索为空和搜索服务故障。"
        prompt += "用 desk_evidence_register 登记真正有出处的推导。"
        prompt += "遇到可选资料缺失时在 gaps 说明，按已有证据作答。"
        prompt += "\nOUTPUT LANGUAGE: " + ("Write all new prose fields in English." if state["output_language"] == "en"
                                            else "使用简体中文填写自然语言字段。")
        prompt += " Preserve tickers, units, evidence IDs and source quotations."
        # Common evidence and upstream inputs precede the task identity and role instructions.
        # Requests with the same tools can then reuse a provider-side prefix.
        materials = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        prompt = ("以下是本轮任务资料。请依据资料后的角色要求提交工件。\n\n任务资料\n"
                  + materials + "\n\n角色要求\n" + prompt)
        metadata = {"market": state["market"], "as_of": state["as_of"], "role": role,
                    "turn": task["turn"], "data_version": state["data_version"]}
        if symbol:
            metadata["symbol"] = symbol
        if name == "debate_round":
            metadata.update({"side": role, "round": task["round"]})
        if name == "verdict":
            metadata["rounds_used"] = inputs["rounds_used"]
        model = {**self.rules.policy.get("models", {}).get("default", {}),
                 **self.rules.policy.get("models", {}).get("per_role", {}).get(role, {})}
        session_key = None
        if state.get("execution_mode") == "lead_session":
            if name in _LEAD_ARTIFACTS:
                session_key = "lead"
                model = {**self.rules.policy.get("models", {}).get("default", {}),
                         **self.rules.policy.get("models", {}).get("per_role", {}).get("lead", {})}
            elif name == "debate_round":
                session_key = f"{symbol}:{role}"
        return {"task_id": task["id"], "attempt_id": task["attempt_id"], "prompt": prompt,
                "schema": self.rules.artifacts[name], "metadata": metadata, "model": model,
                "symbol": symbol, "market": state["market"], "read_sources": True, "session_key": session_key,
                "search_budget": int(role_rule.get("search_budget", 0)) if symbol else 0}

    def _settle(self, tasks, result):
        with self.store.transaction(write=True) as db:
            row = self.store.require(db, self.cycle_id)
            if row["status"] != "running" or row["owner"] != self.owner:
                raise InterruptedError()
            if result.startup_seconds is not None:
                self.store.event(db, self.cycle_id, "host_started", seconds=round(result.startup_seconds, 3))
            self.store.event(db, self.cycle_id, "batch_end", tasks=len(tasks), seconds=round(result.seconds, 3),
                             error=result.error or None)
            for task in tasks:
                current = db.execute("SELECT status, error, attempts FROM tasks WHERE cycle_id = ? AND id = ?",
                                     (self.cycle_id, task["id"])).fetchone()
                role = result.roles.get(task["id"], {})
                if role.get("session_id"):
                    self.store.event(db, self.cycle_id, "task_session", task_id=task["id"],
                                     attempt_id=task["attempt_id"], session_id=role["session_id"])
                if role.get("nudged") or role.get("searches"):
                    self.store.event(db, self.cycle_id, "task_tools", task_id=task["id"],
                                     attempt_id=task["attempt_id"], nudged=role.get("nudged", False),
                                     searches=role.get("searches", []))
                if current["status"] == "done":
                    continue
                status = "failed" if current["attempts"] >= self.attempt_limit else "pending"
                message = (current["error"] or role.get("error") or result.error
                           or "role produced no accepted artifact")[:500]
                db.execute("UPDATE tasks SET status = ?, error = ? WHERE cycle_id = ? AND id = ?",
                           (status, message, self.cycle_id, task["id"]))
                self.store.event(db, self.cycle_id, "task_incomplete", task_id=task["id"], status=status,
                                 attempt_id=task["attempt_id"], error=message)
