进入组合回合。

调用预设组合角色：
`subagent(prompt="角色 portfolio_manager：先加载技能 desk-portfolio-manager，按其执行；cycle_id=…; turn=portfolio; data_version=…; 全部 trade_plan 已在工件里")`

组合经理会读取账户与 trade_plan，合成 portfolio_draft 并提交。
用 `desk_wait(expected={"portfolio_draft": 1})` 等待提交，然后 `desk_read(kind="artifact", name="portfolio_draft")` 核对：
权重与现金合计为 1、单票不超上限、现金不低于下限、换手不超上限。

核对通过后结束本回合。

提交前先用 `desk_contract(name=... )` 核对字段与证据下限。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
