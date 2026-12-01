进入辩论回合。

一句话启动预设辩论团队（成员、任务与依赖都已定义好，不用自己建）：
`desk_team_start(team="debate", focus="20-60 日窗口，该买、卖还是观望？", rounds=2)`

工具会建好 bull / bear、任务 DAG、跑完两轮并返回 members / tasks / artifacts / failed。
用 `desk_read(kind="artifact")` 读取两份 debate_round，然后汇总成裁决：
{
  "symbol": "{{cycle.symbols}} 中的标的", "market": "{{cycle.market}}", "as_of": "{{cycle.as_of}}",
  "role": "researcher", "turn": "debate", "verdict": "偏多/偏空/中性（含 20-60 日判断）",
  "confidence": 0.0, "key_disagreements": ["…"], "open_risks": ["…"], "rounds_used": 2,
  "evidence_ids": ["…"]
}
提交前先调 `desk_contract(name="verdict", role="researcher")` 核对：只允许 symbol/market/as_of/role/turn/evidence_ids/gaps/verdict/confidence/key_disagreements/open_risks/rounds_used/data_version 这些字段，不要加占位字段。
用 desk_submit_artifact 提交 verdict。

如果返回 ok=false（round 1 不齐），先用已有 debate_round 汇总 verdict，不要自己用 send_message 等第 2 轮；确需补轮次时重开一次 desk_team_start。

【本回合边界】只完成本回合的工件并提交；提交后立即停止，不要开始下一回合（引擎会自动下发下一条指令）。

【提交一次】同一工件只提交一次；返回 accepted=true 后不要再提交或改写，直接停止本回合。
