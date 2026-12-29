# Linux 单机服务器部署

在 Ubuntu 24.04 LTS 或更新版本的 x86_64 服务器上，用 systemd 运行 Python 引擎和 DSH Web。投资助手、分析台和模拟账户通过浏览器访问。此部署适用于一位受信任的操作者。

## 准备应用

安装 Python 3.11+ 及对应的 `venv` 模块、Node.js 22.19+（22.x）或 24+、npm 和 OpenSSL。让 systemd 能从系统 `PATH` 找到 Node.js。在 `/opt/ai-trading-automation` 准备 Linux 源码副本，由部署用户安装锁定依赖。应用目录须可被服务用户读取。

```bash
cd /opt/ai-trading-automation
bash scripts/linux/bootstrap.sh
```

## 配置并启动

用以下命令准备服务账户、引擎令牌和 systemd 单元。引擎和 Web 共享 `/var/lib/ai-trading-automation` 数据目录。首次启动自动写入配置模板并关闭自动投资轮次。

```bash
if ! getent passwd ai-trading-automation >/dev/null; then
    sudo useradd --system --user-group --home-dir /var/lib/ai-trading-automation \
        --shell /usr/sbin/nologin ai-trading-automation
fi
sudo install -d -m 0700 /etc/ai-trading-automation/credentials
sudo sh -c '
    umask 077
    file=/etc/ai-trading-automation/credentials/ATA_ACCESS_TOKEN
    if [ ! -s "$file" ]; then openssl rand -hex 32 > "$file"; fi
'
sudo install -m 0644 scripts/linux/ata-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ata-web.service
```

要运行投资助手或分析台，在 `/etc/ai-trading-automation/credentials/DEEPSEEK_API_KEY` 写入一行 DeepSeek API Key。通知使用同目录的 `NOTIFY_WEBHOOK_URL`。凭据由管理员维护，建议文件权限为 `0600`。更新凭据后重启引擎、Web 和已启用的调度服务，使它们重新加载凭据。设置页会显示凭据配置状态。

## 从浏览器访问

在客户端建立 SSH 隧道。默认 Web 端口为 `4567`，引擎内部端口为 `8790`，两者都监听服务器的 `127.0.0.1`。

```bash
ssh -N -L 4567:127.0.0.1:4567 user@server
```

在服务器上读取登录地址，然后在客户端浏览器中打开。地址中的登录令牌仅供本次 Web 进程使用，Web 重启后读取新地址。

```bash
sudo cat /run/ai-trading-automation-web/web.url
```

通过 `sudo journalctl -u ata-engine.service -u ata-web.service -n 80` 查看启动日志。如果需要换端口，在 `/etc/ai-trading-automation/server.conf` 设置 `ATA_WEB_PORT` 和 `INVESTMENT_API_PORT`，重启后同步修改 SSH 隧道两端的 Web 端口。此配置文件存放端口等运行参数，凭据放在 `credentials/`。

## 启用调度

服务器可独立调度宏观日报。任务每次采集最近 24 小时的新闻，保存有采集时间的版本，供投资助手、选股和分析台读取。采集每天按北京时间 09:00、12:30 和纽约时间 09:00、11:30 触发，周末和节假日照常运行。纽约时区自动处理夏令时。

```bash
sudo install -m 0644 scripts/linux/ata-macro-refresh.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ata-macro-refresh.timer
sudo systemctl list-timers ata-macro-refresh.timer
```

`ata-scheduler.service` 负责命令队列、宏观日报和可选的自动投资轮次。手动分析台由 Web 和引擎提供。确认模型与行情连通性以及各市场配置后，可启用调度服务。

```bash
sudo systemctl enable --now ata-scheduler.service
```

如需按计划运行投资轮次，在数据目录的 `config/config.yaml` 中设置 `schedule.auto_rounds_enabled: true`，并检查 `autonomous.enabled`、市场时段与补跑配置。启动调度时会按配置检查漏掉的轮次。要让调度使用研究型分析台，在 `server.conf` 设置 `DESK_RUNNER=1` 并重启引擎和调度服务。

## 备份与从 Windows 切换

切换前停用 Windows 任务调度，并关闭写入同一数据目录的进程。保留一份完整快照，用新 Linux 数据目录先试导入。优先迁移 `runtime/data/portfolio.json`、报告与研究记录，配置逐项合并到 Linux 模板。分析台的 `runtime/desk/jobs-v1.sqlite3` 和对应轮次目录应一起备份，SQLite 用停机快照或其备份接口导出。

启动后核对持仓、现金和成交数，抽查报告与可恢复轮次。DSH 会话可能包含 Windows 工作区绝对路径，单独验证可读性。DPAPI 凭据在 Linux 上重新配置，服务会重新播种产品 profile。确认 Linux 实例能恢复备份，再开启它的自动调度。

升级应用前先停止 `ata-scheduler`、`ata-web`、`ata-engine`，备份数据目录，再更新源码和运行 `bootstrap.sh`。服务启动时会刷新产品文件并保留现有配置。
