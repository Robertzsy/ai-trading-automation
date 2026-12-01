进入交易员回合。

调用预设交易角色：
`subagent(prompt="角色 trader：先加载技能 desk-trader，按其执行；cycle_id=…; turn=trade; data_version=…; 依据 verdict=…")`

交易员会读取快照基准价、按授权书给出买进/卖出/观望方案，并提交 trade_plan。
用 `desk_wait(expected={"trade_plan": 1})` 等待提交，然后 `desk_read(kind="artifact", name="trade_plan")` 核对：
- 基准价是否等于快照 quote 的 price / last_trade_date；
- EV 公式与两个期限是否齐全；
- 是否越过授权书（target_weight、min_confidence）。

核对通过后结束本回合；交易员未提交则重派一次。

提交前先用 `desk_contract(name=... )` 核对字段与证据下限。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
