# AI Trading Automation 2.5.0

[English](RELEASE_NOTES_2.5.0_EN.md)

## 后台分析台

- 在「分析中心 → 分析台」选市场和 1–8 只标的，也可以在投资助手里明确要求启动分析台。提交后可查看轮次进度、证据、角色交付、用量和最终报告。
- 启动时可选择独立任务会话或常驻 Lead 会话。常驻 Lead 复用计划、审阅、裁决和最终综合的会话。多空各自续接第二轮，并读取对手首轮论点。
- 可以取消或恢复轮次。恢复时只重派未完成任务。每轮使用版本固定的数据和规则。最终报告受已接受的风控约束，分析台仅生成研究报告。

## Windows x64 更新

- 已安装用户直接运行 AiTradingAutomation-Setup-x64.exe 覆盖安装，继续使用现有账户、报告与设置。
- 便携版解压到新的程序目录，启动时沿用原数据目录。下载后可用随包提供的 SHA-256 文件校验。
- 内嵌 DSH 版本为 0.2.1-rc.3。

[Windows 安装包、便携包和校验文件](https://github.com/Robertzsy/ai-trading-automation/releases/tag/v2.5.0)
