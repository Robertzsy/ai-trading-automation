进入研究回合。

按 cycle_plan 调用四个预设研究角色（角色说明书在技能里，直接加载即可）：
- subagent(prompt="角色 technical_analyst：先加载技能 desk-technical-analyst，按其执行；cycle_id=…; turn=research; brief=该角色的 brief")
- 同理：desk-fundamentals-analyst、desk-news-analyst、desk-sentiment-analyst

每个角色的 brief 只写任务参数：question / evidence_ids / focus / data_version。
角色会自己读 desk_read(kind="data") 与 desk_read(kind="evidence")，并提交 research_note。

每个角色的 prompt 里写明：提交前用 `desk_contract(name="research_note", role=<角色>)` 核对字段与证据分类下限。

四个角色都返回后，用 desk_read(kind="artifact", name="research_note") 确认四份齐全；
若某个角色未提交，重派该角色一次。确认齐全后结束本回合。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
