# Desk 规则包

本目录是分析台的**全部可调策略**：协议、角色、工件、闸门、团队。
运行时由 `engine/desk/rules.py` 加载并计算版本；改规则不需要改代码。

| 文件 | 作用 |
|---|---|
| `desk.yaml` | 回合协议：8 个回合、fork 点、重试、升级 |
| `policy.yaml` | 工具面、限额、软预算（空=不限）、模型、telemetry、agent-team |
| `prompts/*.md` | 每个回合给 Lead 的指令模板 |
| `roles/*.yaml` | 15 个角色（Lead + 14 执行角色） |
| `artifacts/*.json` | 10 个工件的 JSON Schema |
| `gates/*.yaml` | 5 组声明式闸门 |
| `teams/*.yaml` | 辩论队 / 风险小组（agent-team 机制） |

约定：新增角色必须同时被 `desk.yaml` 或 `teams/*.yaml` 引用，否则加载校验失败；
新增工件必须在 `artifacts/` 有 schema，否则闸门无法校验。
