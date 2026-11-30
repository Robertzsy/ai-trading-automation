# 在 Windows 云服务器托管 AI Trading Automation

此包用 v2.4.0 原版安装程序提供 Python、Node 和应用源码。启动器运行原版 `investment-web`、引擎 API 和后台调度器。四个工作区和设置使用同一套持久化数据。首次启动默认 English、手动模式，模拟账户各有一笔标记为示例的持仓，研究页有一篇英文示例报告。

## 在服务器上第一次打开

1. 腾讯云 Windows 实例选择 **RDP（远程桌面）**。将完整 ZIP 传到服务器并解压到固定目录，例如 `C:\ATA-Host`。可使用 Windows 远程桌面客户端的“显示选项 → 本地资源 → 详细信息 → 驱动器”传输文件。[腾讯云文件传输说明](https://cloud.tencent.com/document/product/1207/53214)
2. 使用将来运行应用的同一个 Windows 用户安装包中的 `AiTradingAutomation-Setup-x64.exe`，保留默认安装位置。长期运行选用专用的普通 Windows 账户。安装结束时取消勾选立即启动桌面版。服务器首次试用可以只在远程桌面里完成，无需设置域名。
3. 双击 `Start-Hosted.cmd`，保留该窗口。看到 **Original Web app ready** 后，双击 `Open-Hosted.cmd`。它会在服务器的默认浏览器打开带本次登录凭据的网址，浏览器完成登录后地址栏会恢复干净的网址。需要现代浏览器，如 Microsoft Edge。
4. 在 **Overview** 切换市场和持仓，在 **Research** 查看示例报告。在 **Settings → Models** 选择提供方并保存你为云端准备的 API Key，然后在 **Investment Assistant** 发送一条消息或通过 **Research** 发起研究。收费取决于实际模型与数据提供方。
5. 首次启动为手动研究。可以在原设置页调整研究、风控、模型和语言。资料及偏好保存在当前用户的 `%LOCALAPPDATA%\AiTradingAutomation-Hosted`，API 凭据通过 Windows DPAPI 保存。关掉启动器后重新启动会继续使用同一份数据。备份整个数据目录，换机器时重新配置密钥。

## 在自己的浏览器中访问

网页监听服务器的 `127.0.0.1:4567`，Python API 监听 `127.0.0.1:8790`。原界面提供助手工具、设置修改和研究能力。获准操作的用户共享这一个投资工作区，适合所有者和受信任的操作者。

1. 确定自己的 HTTPS 子域名。广州属于中国内地，使用域名提供公网服务前，核实该域名和云资源的备案或接入要求。[腾讯云备案说明](https://cloud.tencent.com/document/product/243/18908/)
2. 在 Cloudflare Access 中为**整个子域名及所有路径**创建 Self-hosted 应用，Allow 策略指定允许登录的邮箱。将 Cloudflare Tunnel 的 Windows 连接器安装为服务，把同一个子域名映射到 **HTTP** 服务 `127.0.0.1:4567`；保留浏览器原始 Host 并启用 **Protect with Access**。隧道需传递原应用的 WebSocket 连接。两个应用端口只在回环地址使用，云防火墙无需放行它们。[Cloudflare 官方步骤](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)
3. 在启动窗口按 Ctrl+C，然后在解压目录运行以下命令，把示例子域名替换成真实域名。应用用自己的启动令牌和会话 Cookie 验证访问。

   ```powershell
   .\Start-Hosted.cmd --public-host demo.example.com
   ```

4. 看到就绪消息后，在同一个 Windows 用户的第二个终端运行 `.\Start-Hosted.cmd --copy-link`，将完整登录链接粘贴到自己电脑的浏览器，通过 Access 登录。它属于本次服务的所有者登录凭据，请在私下使用。已登录的浏览器日常可打开干净的 HTTPS 域名。用新的隐私窗口核实未获准的访客会先遇到 Access 登录页。

## 重启后自动运行

Windows 任务计划程序中新建任务，选运行应用的固定用户、**不管用户是否登录都要运行**，触发器选系统启动。程序选择该用户安装目录内的 `python\python.exe`，参数如下，按实际路径和子域名调整：

```text
-s -u "C:\ATA-Host\host.py" --public-host demo.example.com
```

“设置”中取消默认的最长运行时间，选择失败后重启、任务已在运行时不启动新实例。先退出手动启动器，再启动任务。使用同一用户的 `Open-Hosted.cmd` 或 `Start-Hosted.cmd --copy-link` 完成首次登录。重启服务器后验证登录、切换市场及保存设置，研究完成与模型访问需要在已配置凭据后验证。

## 发行来源

随包原版安装器 SHA-256 为 `1677ad6cc75b47e4fd3cb07a003db231c01047a34c9b9ae88553c989aab9eb75`。[项目 v2.4.0 Release](https://github.com/Robertzsy/ai-trading-automation/releases/tag/v2.4.0)
