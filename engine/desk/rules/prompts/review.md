进入研究审阅回合。

先用 `desk_read(kind="artifact", name="research_note")` 读取四份研究笔记，
用 `desk_read(kind="data")` 核对行情/财务的日期与口径。

逐角色检查：证据数量与分类、数据日期、单位/币种/期间口径（累计 vs 单季）、缺口是否披露。
列出：互相矛盾的事实、时效冲突（行情/财务/新闻时点不一致）、口径冲突（同一指标两种数）。
对影响判断的关键缺口写补查 Brief（每角色最多 2 次），补查要求用已登记证据 id。

提交前先用 `desk_contract(name="review_note")` 核对，必须包含 as_of。

【产出：review_note】用 desk_submit_artifact 提交：
{
  "market": "{{cycle.market}}", "as_of": "{{cycle.as_of}}", "role": "lead", "turn": "review",
  "per_role": [{"role": "technical_analyst", "evidence_count": 0, "summary": "…", "gaps": ["…"]}],
  "conflicts": ["…"],
  "followups": [{"role": "…", "brief": "…"}],
  "verdict": "sufficient | followup_needed | blocked",
  "evidence_ids": ["…"]
}

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
