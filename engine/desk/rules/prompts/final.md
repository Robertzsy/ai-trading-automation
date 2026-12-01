进入最终决策回合。

用 `desk_read(kind="artifact")` 读取 verdict / trade_plan / portfolio_draft / risk_review；
只引用已登记证据 id，不改写上游结论。

提交前先调 `desk_contract(name="final_decision", role="final_manager")`：证据下限 total≥6、decision≥4、risk≥2，字段只使用契约列出的。

【产出：final_decision】用 desk_submit_artifact 提交，决策三选一：`BUY`（买进）/ `SELL`（卖出）/ `WATCH`（观望或继续持有）：
{
  "market": "{{cycle.market}}", "as_of": "{{cycle.as_of}}", "role": "final_manager", "turn": "final",
  "summary": "结论先行，含数据质量披露（缺失/过期/口径冲突）",
  "decisions": [{
    "symbol": "…", "action": "BUY | SELL | WATCH", "target_weight": 0.0, "confidence": 0.0,
    "reason": "…", "falsify": "…", "evidence_ids": ["…"]
  }],
  "risks": ["…"],
  "falsify_conditions": ["…"],
  "evidence_ids": ["…"]
}

若风控给出硬否决，决策必须与之一致（不可执行时只能 WATCH）。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
