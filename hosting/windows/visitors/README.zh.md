# 阿里云 Windows 公开演示的访客空间

适用于现有的 aitradinglab.online 和 v2.4.0 托管应用。访客点击“进入演示”后，同一浏览器配置中的标签页共享一个临时空间。其他浏览器、不同浏览器配置和独立的隐私会话分别进入自己的空间。使用同一个浏览器配置的两个人会看到同一份内容。

默认最多同时服务 2 位访客（2 核 2 GB 的机型实测只能稳定承载 2 个空间；内存 ≥ 4 GB 时可用 `-Capacity 3`）。主机内存不足或名额占满时，新访客会看到稍后重试的页面。关闭所有相关标签页并断开连接后，空间空闲 5 分钟会回收。单次访问最长 45 分钟。访客也可打开 `/_visit`，选择“退出并清空空间”。回收会删除该访客的聊天、设置、模拟账户和研究记录。清除浏览器 Cookie 后，旧空间会按超时规则回收。

每位访客使用独立的标准 Windows 账户、数据目录、引擎和 Web 进程。访客只能通过临时凭据向模型代理发请求。演示沿用现有服务端模型密钥，单次请求最多输出 16,384 tokens，每个空间最多 32 次、全站每小时最多 64 次模型请求。额度按请求数控制，实际费用取决于模型、用量和搜索。测试入口关闭真实模型调用。每个空间包含演示持仓、教学示例和现有公开的美股、港股两篇报告。

上述模型白名单与额度写在 `%ProgramFiles%\ATA-VisitorHost\state\site.json` 的 `models` 与 `budgets` 中，改完重启 `ATA Visitor Gateway` 任务即可生效，不必改代码：

```json
"models": ["deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"],
"budgets": { "maxOutputTokens": 16384, "requestsPerVisit": 32, "requestsPerHour": 64, "inFlightPerVisit": 4 }
```

想进一步压低最坏情况下的模型花费，就缩短 `models`（例如只留 `deepseek-flash`，需确认应用默认档位也在其中）或把 `requestsPerHour` 调小。

## 在原实例上验证

使用 64 位 Windows PowerShell 管理员终端。将此更新 ZIP 解压到只有运维人员能修改的目录。另行下载发行页中的 `AiTradingAutomation-Windows-v2.4.0.zip`（约 394 MB），保留 ZIP 原件。安装脚本会核对其 SHA-256、现有站点的界面文件和两份公开报告，并要求安装盘至少 8 GB 空闲。[v2.4.0 发行页](https://github.com/Robertzsy/ai-trading-automation/releases/tag/v2.4.0)

```powershell
.\visitors\Install-VisitorHost.ps1 -PortableZip .\AiTradingAutomation-Windows-v2.4.0.zip -LegacyRoot C:\ATA -Capacity 2
.\visitors\Test-VisitorHost.ps1
```

安装目录为 `%ProgramFiles%\ATA-VisitorHost`。安装会创建专用访客组，限制该组访问原托管目录，并设置仅针对访客的云元数据出站阻止规则。如果现有站点的界面文件与基线哈希不同（例如有意改过品牌图标），安装会拒绝执行并打印实际哈希；确认该改动后再加 `-AcceptLegacyUi` 重跑，即可把它重新登记为基线。

测试只使用 `127.0.0.1:4580`。它会实际创建并回收访客账户，检查跨浏览器聊天与设置、WebSocket、满员以及名额重新分配；可用内存低于所需值时先给出告警。测试成功后会在受保护的状态目录中记录时间及配置指纹。

## 切换和回退

在维护窗口执行以下命令。切换前会验证旧站监听进程、旧启动任务的账户身份和最近一次旁路验证。脚本把旧配置、启动脚本、任务定义和数据备份保存在受保护的 `state\legacy-*` 目录。原站停止后，新网关接管现有隧道使用的 4566、4567 两个回环端口。原共享重置任务在此期间保持停用。DNS、Cloudflare Tunnel 配置和已有的人机验证规则沿用当前设置。

```powershell
.\visitors\Switch-VisitorHost.ps1 -Action Activate
```

切换后，在两个独立浏览器配置中分别进入域名，确认一方创建的聊天和设置只对该配置可见。原活动会话会在切换时断开。需要恢复共享站点时，在同一实例运行以下命令。

```powershell
.\visitors\Switch-VisitorHost.ps1 -Action Rollback
```

若中途失败，保留受保护的状态目录和备份。根据脚本报出的检查项处理。访客回收只针对这次访问的任务、账户和用户配置文件。系统下次启动新网关时也会回收有记录的遗留空间。

## 运行观察

- `state\events.log` 记录网关异常与容量占用。某个空间回收失败时会保留它的名额，并每隔 30 秒自动重试；持续失败会每分钟写一条“名额被未确认回收占用”，此时重启 `ATA Visitor Gateway` 任务可强制重新盘点。
- 网关以 SYSTEM 身份、无交互会话运行；访客任务同样是非交互方式注册，不需要任何人登录桌面。
- 模型密钥来自 `C:\ATA\data\.env`，只在网关进程内使用。更换密钥后需要重启 `ATA Visitor Gateway` 任务。
- 激活后 `ATA Host` 与 `ATA Demo Reset` 保持停用，原来的 `enter.py` 不再参与转发；回退会恢复它们。
