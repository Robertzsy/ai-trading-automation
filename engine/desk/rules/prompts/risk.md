进入风控回合。

一句话启动预设风险团队：
`desk_team_start(team="risk_panel", focus="评估本轮方案的执行边界与仓位", rounds=1)`

工具会建好 risk_aggressive / risk_conservative / risk_neutral / risk_manager，
跑完后返回三份 risk_view 与一份 risk_review。
用 `desk_read(kind="artifact")` 核对：
- 硬否决是否写明依据；
- 决策是否与风险经理的结论一致；
- 数据版本是否一致。

确认后结束本回合。

如果返回 ok=false，按返回的 fallback 中的 members/tasks 逐条调用 spawn_teammate / team_task_create 执行；风险经理的 risk_review 是最终裁决。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
