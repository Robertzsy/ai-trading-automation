"""DSH bridge: the engine-side half of autonomous investment rounds (P3).

The engine scheduler calls the registered cycle runner at each round time.
This module builds the DSH headless bridge runner: it spawns a one-shot
`dsh --profile investment "<task>"` session (the same DSH app the desktop
conversation uses), which researches and submits decisions through the
`investment_*` tools; the runner then reads the engine-written audit for the
**authoritative** decisions/execution facts and returns the cycle result the
scheduler folds into the round report.

Fail-safe: fills only ever happen inside `submit_decisions` under the paper
broker's portfolio lock, and audits are atomically written — a crashed
headless run can lose a round but can never duplicate fills.
"""
from __future__ import annotations

from engine.research_process import run_headless

import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from engine.config import cfg
from engine.paths import APP_ROOT, data_root, runtime_dir
from engine.server_mode import ENVIRONMENT_CREDENTIALS_PATCH, SERVER_TOOLS_PATCH, is_server_mode

logger = logging.getLogger("ai-trading-automation.dsh-bridge")

AUDIT_DIR = runtime_dir() / "trading" / "audit"
_MAX_REPORT_CHARS = 20000


def _bridge_config() -> Dict[str, Any]:
    return dict(cfg.autonomous.get("dsh_bridge", {}) or {})


def _resolve_app_dir() -> Optional[Path]:
    configured = (
        os.getenv("AI_TRADING_AUTOMATION_APP_DIR") or os.getenv("INVESTMENT_AUTO_APP_DIR") or ""
    ) or str(_bridge_config().get("app_dir", "") or "")
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            path = APP_ROOT / path
        return path if (path / "node_modules" / "@deepseek-ai" / "dsh").exists() else None
    default = APP_ROOT / "app"
    return default if (default / "node_modules" / "@deepseek-ai" / "dsh").exists() else None


def _is_product_data_home(path: Path) -> bool:
    """Whether this directory is AI Trading Automation's own DSH data root.

    The marker is ``settings.yaml`` at the root: the product writes it, and a
    DSH installation belonging to some *other* project does not have it (that
    home carries profiles/agent-home/sessions/attachments, but neither
    settings.yaml nor a product config/ tree).

    This distinction is what keeps rounds self-contained on a machine running
    several DSH-based projects. See ``_resolve_dsh_home``.
    """
    try:
        return path.is_dir() and ((path / "settings.yaml").is_file() or ((path / "settings.yaml.imported").is_file() and (path / "profiles/investment-web/package.json").is_file()))
    except OSError:
        return False


def _resolve_dsh_home(app_dir: Path) -> str:
    """Resolve the DSH home background rounds run in.

    Rounds must live in a home this product owns, because
    ``_sync_internal_home`` copies the model/provider selection *and* (in dev)
    the credentials from it. Pointing rounds at a foreign home has two
    consequences, both observed in the field:

      * the round writes profiles/presets/storages into someone else's home;
      * it inherits that home's ``.credentials.yaml``, which another DSH
        version may have written in a format this build rejects — every round
        then dies during DSH boot.

    So the ambient ``DSH_HOME`` is honoured only when it is genuinely ours;
    otherwise it is ignored rather than trusted. Precedence:

      1. ``autonomous.dsh_bridge.dsh_home`` — explicit product configuration.
      2. ``DSH_HOME`` — when it points at a home this product owns (this is how
         the packaged desktop shell drives the engine).
      3. ``%LOCALAPPDATA%\\InvestmentAuto`` — the installed data root.
      4. ``<app>/dev-home`` — the in-repo development home.
    """
    if is_server_mode():
        return str(data_root())

    configured = str(_bridge_config().get("dsh_home", "") or "")
    if configured:
        # Resolved against the app root (like app_dir) so a relative value cannot
        # depend on the engine process's working directory.
        path = Path(configured)
        if not path.is_absolute():
            path = APP_ROOT / path
        return str(path)

    env_home = os.getenv("DSH_HOME", "")
    if env_home and _is_product_data_home(Path(env_home)):
        return env_home

    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        installed = Path(local_app_data) / "InvestmentAuto"
        if _is_product_data_home(installed):
            return str(installed)

    dev_home = app_dir / "dev-home"
    return str(dev_home) if dev_home.exists() else ""


def _round_task(market: str, cycle_type: str, context: Mapping[str, Any]) -> str:
    catch_up = bool(context.get("catch_up"))
    submit = bool(cfg.autonomous.get("auto_execute", False)) and (not catch_up or bool(cfg.autonomous.get("trade_on_catch_up", False)))
    if context.get("close_trial"):
        submit = False
    scheduled_at = context.get("scheduled_at")
    schedule_text = scheduled_at.isoformat(timespec="minutes") if isinstance(scheduled_at, datetime) else str(scheduled_at or "")
    kind = "收盘复盘轮次" if cycle_type == "close" else "盘中轮次"
    return (
        f"你在执行 AI Trading Automation 的 {market.upper()} 市场{kind}（计划时间 {schedule_text}，"
        f"{'启动补跑' if catch_up else '准时运行'}）。\n\n"
        f"这是自主调度轮次。必须调用一次 investment_analysis_workflow(market=\"{market}\", "
        f"label=\"{context.get('label', 'auto')}\", submit={'true' if submit else 'false'})，由固定工作流完成四类基础研究、多空辩论、"
        f"研究经理、个股交易员、组合构建、三方风险辩论、风险经理和最终组合经理。不要自行简化步骤，"
        f"也不要绕过该工具直接调用 investment_submit_decisions。\n\n"
        f"工具返回的检查点、硬风控结果、成交和拒绝清单是唯一事实。最后按本轮规定的输出语言简要复述最终决策、"
        f"成交/拒绝、研究失败的故障安全处理和风险提示，不得编造成交。"
    )


def _analysis_task(
    market: str,
    symbols: Sequence[str],
    *,
    symbols_source: str,
    label: str,
    submit: bool,
    cycle_id: str,
) -> str:
    """Task text for a fixed-workflow ANALYSIS round (web-launched or resume).

    Two blocks, one fixed entry: when symbols are given the round analyzes
    exactly those and never re-screens; otherwise the fixed workflow performs
    its own screening fallback (autonomous rounds only — the manual launcher
    rejects empty symbols). submit=False always for web-launched rounds —
    trading stays behind the user's later explicit approval.

    The symbol list is embedded as STRICT JSON (json.dumps) so the model is
    never asked to repair a hand-built parameter literal.
    """
    symbol_list_json = json.dumps([str(symbol) for symbol in symbols], ensure_ascii=False)
    if symbols:
        scope_text = (
            f"本轮目标标的是用户/流程指定的证券：{symbol_list_json}。"
            "固定工作流只分析这些标的；持仓信息仅作为组合上下文，不得擅自把选股池或持仓中的其他标的"
            "纳入本轮目标列表，也不得再次运行全市场选股。"
        )
    else:
        scope_text = "本轮未指定标的，由固定工作流内部执行选股（最新选股缓存 + 持仓）确定目标。"
    return (
        f"你在执行 AI Trading Automation 的 {market.upper()} 市场固定投资分析流程"
        f"（轮次 id {cycle_id}，标签 {label}）。\n\n"
        f"必须调用一次 investment_analysis_workflow(market=\"{market}\", "
        f"{'symbols=' + symbol_list_json + ', ' if symbols else ''}"
        f"symbols_source=\"{symbols_source}\", submit={'true' if submit else 'false'}, "
        f"cycle_id=\"{cycle_id}\", label=\"{label}\")，由固定工作流完成四类基础研究、多空辩论、"
        f"研究经理、个股交易员、组合草案、三方风险辩论、风险经理和最终组合经理。不要自行简化步骤、"
        f"不要自己调用行情/新闻工具重写这套分析，也不要绕过该工具直接调用 investment_submit_decisions。\n\n"
        f"{scope_text}\n\n"
        f"工具返回的检查点与最终决策是唯一事实。最后按本轮规定的输出语言简要复述最终决策、研究失败标的的故障安全处理"
        f"与风险提示，不得编造成交。"
    )


def _internal_home(home: str | Path) -> Path:
    """Background rounds live in their own DSH home so their sessions
    (the headless top session and every role subagent) never leak into the
    user's session store."""
    return Path(home) / "agent-home"


def _uses_file_credentials(app_dir: Path, home: str) -> bool:
    """Keep development's file provider without disabling desktop DPAPI.

    A missing token alone does not identify development: desktop rounds may
    still need DPAPI when the token is absent. The desktop data-directory
    marker and installed home take precedence over any leftover plaintext file.
    """
    if (
        os.getenv("ATA_ACCESS_TOKEN", "").strip()
        or os.getenv("IA_ACCESS_TOKEN", "").strip()
        or os.getenv("AI_TRADING_AUTOMATION_DATA_DIR", "").strip()
        or os.getenv("INVESTMENT_AUTO_DATA_DIR", "").strip()
    ):
        return False
    if not home:
        return False
    main_home = Path(home).resolve()
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data and main_home == (Path(local_app_data) / "InvestmentAuto").resolve():
        return False
    return main_home == (app_dir / "dev-home").resolve() or (main_home / ".credentials.yaml").is_file()


# The base patch hardcodes a fallback engine URL and carries no token, because
# the desktop shell passes both through the child environment. A headless round
# started by this bridge cannot rely on that: measured on the desktop, a round
# failed rc=1 with "MISSING_CREDENTIAL: no API key for provider route
# deepseek-official" whenever ATA_ACCESS_TOKEN was absent or empty, because the
# bridge then skipped --patch entirely. Skipping it is the worst outcome, not a
# safe default: without the patch the default `.credentials.yaml` provider is
# left enabled and the DPAPI provider is never inserted, so no credentials
# service exists at all.
_SESSION_PATCH_NAME = "dpapi-credentials.session.yml"


def _write_session_patch(base_patch: Path, target_dir: Path) -> Path:
    """Write a round-local copy of the DPAPI patch with this session's engine
    URL and access token baked in.

    The provider reads `config.engineUrl` / `config.token` and only prefers the
    environment when it is set, so baking both in makes the round correct even
    when the environment is missing or stale. The token may legitimately be
    empty (the engine then runs tokenless on loopback); an empty value must not
    stop the patch from being applied, which is why it is written rather than
    used as a condition.
    """
    template = base_patch.read_text(encoding="utf-8")
    engine_url = os.getenv("INVESTMENT_ENGINE_URL", "").strip()
    api_port = os.getenv("INVESTMENT_API_PORT", "").strip()
    if not engine_url and api_port:
        engine_url = f"http://127.0.0.1:{api_port}"
    token = (os.getenv("ATA_ACCESS_TOKEN") or os.getenv("IA_ACCESS_TOKEN") or "").strip()

    lines = template.splitlines(keepends=True)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("engineUrl:"):
            out.append(f"        engineUrl: '{engine_url}'\n")
            out.append(f"        token: '{token}'\n")
        else:
            out.append(line)
    target_dir.mkdir(parents=True, exist_ok=True)
    session_patch = target_dir / _SESSION_PATCH_NAME
    session_patch.write_text("".join(out), encoding="utf-8")
    return session_patch


def _sync_internal_home(app_dir: Path, main_home: Path, internal_home: Path, *, file_credentials: bool) -> None:
    """Prepare the internal home before one headless round.

    - Product-owned trees (profiles/presets/skills/plugins) are force-seeded
      from the shipped app/ — the internal home carries the same composition
      (including the fixed workflow row) as the main home.
    - Headless user overrides and their declared local plugins follow the
      main research profile. Live model/provider choices from the web and
      global settings are applied afterward; Web/session services stay out.
    - The settings storages (model/provider selection) are copied from the
      main home so background rounds use the user's configured model; the
      session-plane files (workspace.json, session projections) are NOT
      copied — that is the isolation point.
    - Dev mode (file credential provider) resolves credentials from the main
      home's .credentials.yaml; mirror it into the internal home so the
      default credentials provider keeps working. Production rounds use the
      DPAPI overlay through the engine API and need no file.
    """
    from engine import dsh_home

    internal_home.mkdir(parents=True, exist_ok=True)
    dsh_home.seed_dsh_home(app_dir, internal_home, force=True)
    # rc.3 Settings persists live model/provider choices in the active profile
    # patch. Retain research overrides; only shared rows may come from Web.
    import yaml

    # Locale is a browser-only entry; research output language is already
    # frozen on the run and passed explicitly to each headless invocation.
    shared_ids = {"llm", "llm-deepseek", "llm-pi-ai", "investment-research-search"}
    overrides = []
    plugin_names: set[str] = set()
    headless_profile = main_home / "profiles" / "investment"

    def collect_plugins(node):
        if isinstance(node, yaml.MappingNode):
            fields = {key.value: value for key, value in node.value}
            module = fields.get("name")
            if "id" in fields and isinstance(module, yaml.ScalarNode):
                if re.fullmatch(r"(?:@[A-Za-z0-9_-][A-Za-z0-9_.-]*/)?[A-Za-z0-9_-][A-Za-z0-9_.-]*", module.value):
                    plugin_names.add(module.value)
            for key, value in node.value:
                if key.value != "config":
                    collect_plugins(value)
        elif isinstance(node, yaml.SequenceNode):
            for child in node.value:
                collect_plugins(child)

    for source in (headless_profile / "cordis.patch.yml", main_home / "profiles" / "investment-web" / "cordis.patch.yml", main_home / "cordis.patch.yml"):
        if not source.is_file():
            continue
        document = source.read_text(encoding="utf-8-sig")
        if source.parent == headless_profile and "# AI Trading Automation 2.0" in document and "id: investment-tools" in document:
            raise ValueError(f"Migrate the main research profile before syncing its overrides: {source}")
        tree = yaml.compose(document, Loader=yaml.BaseLoader)
        if tree is None:
            continue
        if not isinstance(tree, yaml.SequenceNode):
            raise ValueError(f"Invalid DSH configuration patch: {source}")
        for row in tree.value:
            if not isinstance(row, yaml.MappingNode):
                continue
            row_id = next((value.value for key, value in row.value if key.value == "id"), "")
            if source.parent == headless_profile or row_id in shared_ids:
                overrides.append(document[row.start_mark.index:row.end_mark.index].rstrip())
            if source.parent == headless_profile:
                collect_plugins(row)
    # Only explicitly declared headless plugins follow user overrides. Web UI
    # plugins, sessions and unrelated node_modules are not copied into research.
    internal_profile = internal_home / "profiles" / "investment"
    for name in sorted(plugin_names):
        plugin = headless_profile / "node_modules" / name
        destination = internal_profile / "node_modules" / name
        if not plugin.is_dir() or plugin.resolve() == destination.resolve():
            continue
        if not destination.resolve().is_relative_to(internal_profile.resolve()):
            raise ValueError(f"Internal plugin target escapes its profile: {destination}")
        shutil.copytree(plugin, destination, dirs_exist_ok=True)
    target = internal_home / "profiles" / "investment" / "cordis.patch.yml"
    if target.parent.is_dir():
        # Node spans begin after the '- ' list prefix. Rebuild the sequence
        # without decoding !!js expressions or resolving credential references.
        target.write_text("\n".join("- " + row for row in overrides) + "\n" if overrides else "[]\n", encoding="utf-8")
    storages_source = main_home / "storages"
    if storages_source.is_dir():
        storages_target = internal_home / "storages"
        storages_target.mkdir(parents=True, exist_ok=True)
        for child in storages_source.iterdir():
            if not child.is_file():
                continue
            if child.name in {"workspace.json", "session_projcache.json"}:
                continue  # session-plane state stays in the user's home
            try:
                shutil.copy2(child, storages_target / child.name)
            except OSError:
                logger.debug("[DSH-BRIDGE] internal home sync skipped %s", child.name)
    if file_credentials:
        credentials = main_home / ".credentials.yaml"
        if credentials.is_file():
            try:
                shutil.copy2(credentials, internal_home / ".credentials.yaml")
            except OSError:
                logger.debug("[DSH-BRIDGE] internal home credentials mirror skipped")


def _cycle_id(market: str, context: Mapping[str, Any]) -> str:
    label = str(context.get("label", "auto"))[:40]
    scheduled_at = context.get("scheduled_at")
    stamp = scheduled_at.strftime("%Y%m%dT%H%M") if isinstance(scheduled_at, datetime) else ""
    raw = f"{stamp or datetime.now().strftime('%Y%m%dT%H%M')}-{market}-{label}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip("-")[:120]


def _latest_audit_since(market: str, label: str, since: float) -> Optional[Dict[str, Any]]:
    if not AUDIT_DIR.exists():
        return None
    candidates = []
    for path in AUDIT_DIR.glob("*.json"):
        try:
            if path.stat().st_mtime >= since and path.name.endswith(f"-{market}-{label}.json"):
                candidates.append(path)
        except OSError:
            continue
    if not candidates:
        return None
    latest = max(candidates, key=lambda path: path.stat().st_mtime)
    try:
        payload = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"audit_file": str(latest), "error": f"审计不可读: {exc}"}
    if not isinstance(payload, Mapping):
        return {"audit_file": str(latest), "error": "审计结构异常"}
    return {"audit_file": str(latest), **dict(payload)}


class DshBridgeRunner:
    """Cycle runner: spawn a headless DSH round, then fold in engine truth."""

    def __init__(
        self,
        *,
        app_dir: Path,
        node: Optional[str] = None,
        dsh_home: str = "",
        timeout_seconds: Optional[int] = None,
    ) -> None:
        self.app_dir = Path(app_dir)
        self.bin = self.app_dir / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
        if not self.bin.exists():
            raise RuntimeError(f"DSH CLI not found under {self.app_dir}")
        self.node = node or shutil.which("node") or "node"
        self.dsh_home = dsh_home
        configured_timeout = int(_bridge_config().get("node_timeout_seconds", 0) or 0)
        self.timeout_seconds = int(timeout_seconds or configured_timeout or 1800)

    def _spawn(self, market: str, task: str, label: str, cycle_id: str, *, language: str | None = None,
               catch_up: bool = False, timeout_limit: int | None = None) -> Dict[str, Any]:
        """Run one headless DSH round (shared by scheduled and analysis rounds)."""
        from engine.subprocess_utils import decode_subprocess_output, hidden_subprocess_kwargs

        from engine import analysis_runs
        from engine.localization import output_language
        server = is_server_mode()
        if server and not os.getenv("DEEPSEEK_API_KEY", "").strip():
            error = "Linux background research requires the DEEPSEEK_API_KEY service credential"
            self._fail_running(cycle_id, error)
            return {"status": "error", "error": error}
        saved_run = analysis_runs.get(cycle_id)
        language = saved_run.get("output_language", "zh") if saved_run else (language or output_language())
        task += "\nOUTPUT LANGUAGE: " + ("Use English for all generated prose. Preserve codes, numbers, currencies and original citations." if language == "en" else "所有新生成的解释使用简体中文，机器字段与原始引用保持原样。")
        env = dict(os.environ)
        env["ATA_OUTPUT_LANGUAGE"] = language
        env["DSH_TELEMETRY_DISABLED"] = "1"
        # Research children can use their tools without interactive prompts.
        # The coordinator guard forbids background coding/self-repair.
        env["DSH_PERMISSION_MODE"] = "read-only" if server else "danger-full-access"
        env["ATA_AUTONOMOUS_ROUND"] = "1"
        if saved_run and saved_run.get("research_study"):
            env["ATA_READONLY_STUDY"] = saved_run["research_study"]
            task += "\n本轮为只读研究对照，submit=false，不得调用提交或任何交易写操作。"
        env["INVESTMENT_CYCLE_ID"] = cycle_id
        env["ATA_ROUND_CATCH_UP"] = "1" if catch_up else "0"
        # Give workflow cancellation/disposal time to finish before Python's
        # hard process timeout. Identical 30-minute deadlines used to race.
        timeout = min(self.timeout_seconds, timeout_limit) if timeout_limit is not None else self.timeout_seconds
        env["ATA_ROUND_DEADLINE_MS"] = str(int((time.time() + max(1, timeout - 30)) * 1000))
        # Point the round's investment tools at the engine API. The shell
        # passes INVESTMENT_ENGINE_URL to the web process only; the engine
        # process knows its own API port (INVESTMENT_API_PORT) instead.
        api_port = os.getenv("INVESTMENT_API_PORT", "").strip()
        engine_url = os.getenv("INVESTMENT_ENGINE_URL", "").strip()
        if not engine_url and api_port:
            engine_url = f"http://127.0.0.1:{api_port}"
        if engine_url:
            env["INVESTMENT_ENGINE_URL"] = engine_url
        home = self.dsh_home or _resolve_dsh_home(self.app_dir)
        file_credentials = not server and _uses_file_credentials(self.app_dir, home)
        if home:
            # Isolate background rounds into an internal home (sessions never
            # surface in the product session bar) while inheriting settings
            # and dev credentials from the user's home.
            internal = _internal_home(home)
            if server and saved_run and saved_run.get("scheduled_slot"):
                # DSH indexes every session projection in its home at startup.
                # Reuse today's isolated home, never load months of old subagents.
                # Durable rounds and retry checkpoints live in the engine.
                internal = internal.parent / "scheduled-homes" / time.strftime("%Y-%m-%d")
            try:
                _sync_internal_home(self.app_dir, Path(home), internal, file_credentials=file_credentials)
            except Exception as exc:  # noqa: BLE001 - stop before a stale profile can run
                logger.warning("[DSH-BRIDGE:%s] internal home sync failed: %s", market, exc)
                error = f"后台运行配置同步失败，未启动研究: {exc}"
                self._fail_running(cycle_id, error)
                return {"status": "error", "error": error}
            env["DSH_HOME"] = str(internal)
        command = [self.node, str(self.bin), "--profile", "investment"]
        # Desktop rounds always install DPAPI, even without a token. Source
        # development keeps the file provider used by dev.ps1's settings page.
        dpapi_patch = self.app_dir / "profiles" / "patches" / "dpapi-credentials.yml"
        if server:
            command += ["--patch", str(self.app_dir / ENVIRONMENT_CREDENTIALS_PATCH),
                        "--patch", str(self.app_dir / SERVER_TOOLS_PATCH)]
        elif dpapi_patch.exists() and not file_credentials:
            try:
                session_patch = _write_session_patch(dpapi_patch, self.app_dir / "runtime" / "dsh-patches")
            except OSError as exc:
                # A read-only install must not lose credentials: fall back to the
                # shipped patch, which still installs the provider row.
                logger.warning("[DSH-BRIDGE:%s] session patch write failed, using shipped patch: %s", market, exc)
                session_patch = dpapi_patch
            command += ["--patch", str(session_patch)]
        command.append(task)
        start_monotonic = time.monotonic()
        start_wall = time.time()
        logger.info("[DSH-BRIDGE:%s] spawning headless round (label=%s)", market, label)
        try:
            completed = run_headless(
                command,
                cycle_id=cycle_id,
                capture_output=True,
                timeout=timeout,
                env=env,
                **hidden_subprocess_kwargs(),
            )
        except InterruptedError:
            return {"status": "cancelled", "reason": "research_stopped"}
        except subprocess.TimeoutExpired as exc:
            logger.exception("[DSH-BRIDGE:%s] headless round timed out", market)
            self._fail_running(cycle_id, f"DSH 轮次超时（>{timeout}s），检查点保留")
            return {
                "status": "error",
                "error": f"DSH 轮次超时（>{timeout}s）",
                "stderr_tail": decode_subprocess_output(exc.stderr)[-1000:],
            }
        except OSError as exc:
            logger.exception("[DSH-BRIDGE:%s] headless spawn failed", market)
            self._fail_running(cycle_id, f"无法启动 DSH 进程: {exc}")
            return {"status": "error", "error": f"无法启动 DSH 进程: {exc}"}

        stdout = decode_subprocess_output(completed.stdout).strip()
        stderr = decode_subprocess_output(completed.stderr).strip()
        report_text = stdout[:_MAX_REPORT_CHARS]
        if completed.returncode != 0:
            self._fail_running(cycle_id, f"DSH 轮次进程失败（rc={completed.returncode}）")
            logger.error("[DSH-BRIDGE:%s] headless round failed rc=%s: %s", market, completed.returncode, stderr[-800:])
            return {
                "status": "error",
                "error": f"DSH 轮次进程失败（rc={completed.returncode}）",
                "report_text": report_text or None,
                "stderr_tail": stderr[-1000:],
            }
        return {
            "status": "generated",
            "output_language": language,
            "report_text": report_text or "DSH 轮次未输出总结。",
            "label": label,
            "elapsed_seconds": round(time.monotonic() - start_monotonic, 1),
            "_start_wall": start_wall,
        }

    @staticmethod
    def _fail_running(cycle_id: str, error: str) -> None:
        from engine import analysis_runs
        run = analysis_runs.get(cycle_id)
        if run is not None and run.get("status") == "running":
            analysis_runs.finish({"cycle_id": cycle_id, "error": error}, failed=True)

    def __call__(self, market: str, cycle_type: str, context: Mapping[str, Any]) -> Dict[str, Any]:
        from engine.scheduler import _auto_rounds_enabled
        if context.get("trigger") != "manual" and (not _auto_rounds_enabled() or cfg.autonomous.get("operation_mode", "automatic") != "automatic"):
            return {"status": "skipped", "reason": "automatic_research_disabled"}
        label = str(context.get("label", "auto"))[:40]
        key = _cycle_id(market, context)
        if market == "us" and is_server_mode() and context.get("trigger", "scheduled") == "scheduled":
            from engine import analysis_runs, portfolio_agent
            run = analysis_runs.get(key)
            if portfolio_agent.is_agent(run):
                return portfolio_agent.run_round(run, context, self.app_dir, self.timeout_seconds)
            if portfolio_agent.enabled(market) and not context.get("catch_up") and not run:
                raise RuntimeError("Portfolio Agent requires an admitted scheduled round")
        if context.get("retry_timeout") is not None:
            task = _analysis_task(market, context["retry_symbols"], symbols_source="screening",
                                  label=label, submit=context["retry_submit"], cycle_id=key)
        else:
            task = _round_task(market, cycle_type, context)
        spawned = self._spawn(market, task, label, key, language=context.get("output_language"),
                              catch_up=bool(context.get("catch_up")), timeout_limit=context.get("retry_timeout"))
        if spawned.get("status") != "generated":
            return spawned
        if context.get("close_trial"):
            return dict(status="generated", report_text=spawned.get("report_text"), label=label,
                        elapsed_seconds=spawned.get("elapsed_seconds"), output_language=spawned.get("output_language","zh"),
                        research_study=context["close_trial"]["arm"], close_trial=context["close_trial"])
        audit = _latest_audit_since(market, label, spawned.pop("_start_wall"))
        result: Dict[str, Any] = {
            "status": "generated",
            "report_text": spawned.get("report_text") or "DSH 轮次未输出总结。",
            "label": label,
            "elapsed_seconds": spawned.get("elapsed_seconds"),
            "output_language":spawned.get("output_language","zh"),
        }
        if audit is None:
            result["warnings"] = ["轮次未产生决策审计（可能未提交决策或标的全部放弃）"]
            result["execution"] = {"fills": [], "rejected": []}
            result["decisions"] = []
        elif audit.get("error"):
            result["warnings"] = [str(audit.get("error"))]
            result["execution"] = {"fills": [], "rejected": []}
        else:
            result["decisions"] = audit.get("decisions", [])
            result["execution"] = audit.get("execution", {"fills": [], "rejected": []})
            result["risk"] = audit.get("risk", {})
            result["mandate"] = audit.get("mandate", {})
            result["audit_file"] = audit.get("audit_file")
        logger.info("[DSH-BRIDGE:%s] round finished: fills=%s", market, len(result.get("execution", {}).get("fills", [])))
        return result

    def run_analysis_round(
        self,
        market: str,
        *,
        symbols: Sequence[str],
        symbols_source: str,
        label: str,
        submit: bool,
        cycle_id: str,
    ) -> Dict[str, Any]:
        """One fixed-workflow ANALYSIS round (no engine-side audit folding).

        The workflow itself posts its checkpoints and final result into
        ``runtime/analysis_runs`` through the engine API; the caller folds
        that durable record instead of trading audits (analysis-only rounds
        never submit, so no audit is expected).
        """
        task = _analysis_task(
            market,
            list(symbols or []),
            symbols_source=symbols_source,
            label=label,
            submit=submit,
            cycle_id=cycle_id,
        )
        return self._spawn(market, task, label, cycle_id)


def install_dsh_runner() -> bool:
    """Register the bridge runner on the scheduler when enabled and available."""
    if not bool(_bridge_config().get("enabled", True)):
        logger.info("[DSH-BRIDGE] disabled by autonomous.dsh_bridge.enabled=false")
        return False
    app_dir = _resolve_app_dir()
    if app_dir is None:
        logger.warning("[DSH-BRIDGE] DSH app dir not found (set AI_TRADING_AUTOMATION_APP_DIR or autonomous.dsh_bridge.app_dir)")
        return False
    from engine.scheduler import set_cycle_runner

    from engine import portfolio_agent
    if portfolio_agent.enabled("us"):
        worker = app_dir.parent / "scripts/linux/agent-review"
        for name in ("scheduled.py", "collect.py", "measurements.py", "review.py", "research.mjs"):
            if not (worker / name).is_file():
                raise RuntimeError(f"Missing Portfolio Agent worker file {name}")
        logger.info("[DSH-BRIDGE] scheduled US paper policy %s", portfolio_agent.VERSION)
    set_cycle_runner(DshBridgeRunner(app_dir=app_dir))
    logger.info("[DSH-BRIDGE] cycle runner installed from %s", app_dir)
    return True
