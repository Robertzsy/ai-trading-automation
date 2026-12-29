"""Managed subprocesses for collection and the headless DSH role host."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from engine.dsh_home import seed_dsh_home
from engine.paths import APP_ROOT
from engine.research_process import run_headless, stop_process_tree
from engine.server_mode import ENVIRONMENT_CREDENTIALS_PATCH, is_server_mode
from engine.subprocess_utils import hidden_subprocess_kwargs

from . import storage
from .store import encode


@dataclass
class TurnResult:
    error: str = ""
    seconds: float = 0.0
    roles: dict = field(default_factory=dict)
    startup_seconds: float | None = None


def engine_address():
    port = os.getenv("INVESTMENT_API_PORT") or "8790"
    return os.getenv("INVESTMENT_ENGINE_URL") or f"http://127.0.0.1:{port}"


def _first_existing(*candidates):
    return next((Path(candidate) for candidate in candidates if candidate and Path(candidate).is_file()), None)


def resolve_node():
    if os.name != "nt":
        return _first_existing(os.getenv("DSH_NODE"), shutil.which("node"))
    installed = Path(os.getenv("LOCALAPPDATA", "")) / "Programs/InvestmentAuto/node/node.exe"
    return _first_existing(os.getenv("DSH_NODE"), APP_ROOT / "build/runtime/node/node.exe", installed, shutil.which("node"))


def resolve_dsh(app_dir):
    relative = "node_modules/@deepseek-ai/dsh/lib/bin.js"
    if os.name != "nt":
        return _first_existing(os.getenv("DSH_BIN"), app_dir / relative)
    installed = Path(os.getenv("LOCALAPPDATA", "")) / "Programs/InvestmentAuto/app"
    return _first_existing(os.getenv("DSH_BIN"), app_dir / relative, installed / relative)


def collect_snapshot(state, rules, deadline, stopped):
    """A slow data provider is cancelled with its own process tree."""
    with tempfile.TemporaryDirectory(prefix="ata-desk-data-") as directory:
        request = Path(directory) / "request.json"
        result = Path(directory) / "snapshot.json"
        request.write_text(encode({
            "market": state["market"], "symbols": state["symbols"], "as_of": state["as_of"],
            "historical": state["historical"], "cutoff_at": state.get("cutoff_at"), "rules": rules,
        }), encoding="utf-8")
        command = [sys.executable, "-m", "engine.desk.collect", str(request), str(result)]
        completed = run_headless(command, cycle_id=state["cycle_id"],
                                 timeout=max(0.1, deadline - time.monotonic()), env=dict(os.environ),
                                 cancel_requested=stopped, cwd=str(APP_ROOT), **hidden_subprocess_kwargs())
        if completed.returncode or not result.is_file():
            raise RuntimeError("data collector failed to produce a snapshot")
        return json.loads(result.read_text(encoding="utf-8"))


class DeskBridge:
    def __init__(self, rules, *, engine_url, token, market, app_dir=None):
        self.engine_url = engine_url
        self.token = token
        self.app_dir = Path(app_dir or os.getenv("AI_TRADING_AUTOMATION_APP_DIR") or APP_ROOT / "app")
        self.profile = rules.policy.get("desk", {}).get("profile", "investment-desk")
        self.home = storage.desk_root() / "worker-home"
        self.node = resolve_node()
        self.dsh = resolve_dsh(self.app_dir)
        self._ready = False
        self._directory = None
        self._process = None

    def ensure_ready(self):
        if self._ready:
            return
        if not self.node or not self.dsh:
            raise RuntimeError("DSH runtime unavailable: install the bundled Node and DSH runtime")
        seed_dsh_home(self.app_dir, self.home, force=True)
        target = self.dsh.parents[3] if self.dsh.parent.name == "lib" else self.app_dir / "node_modules"
        if not target.is_dir():
            raise RuntimeError("DSH runtime node_modules directory unavailable")
        link = self.home / "profiles" / "node_modules"
        if not link.exists():
            if os.name == "nt":
                new_link = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                                          capture_output=True, **hidden_subprocess_kwargs())
                if new_link.returncode and not link.exists():
                    raise RuntimeError("could not link the desk profile to the DSH runtime")
            else:
                try:
                    link.symlink_to(target, target_is_directory=True)
                except FileExistsError:
                    pass
        self._ready = True

    def _launch(self):
        self.ensure_ready()
        source = "environment" if is_server_mode() else os.getenv("ATA_DESK_CREDENTIAL_SOURCE", "auto").strip().lower()
        if source not in {"auto", "environment", "dpapi"}:
            raise ValueError("ATA_DESK_CREDENTIAL_SOURCE must be auto, environment or dpapi")
        if source == "environment" and not os.getenv("DEEPSEEK_API_KEY", "").strip():
            raise ValueError("Desk credential source is environment but DEEPSEEK_API_KEY is missing")
        patch = self.app_dir / "profiles/patches/dpapi-credentials.yml"
        use_dpapi = source == "dpapi" or (source == "auto" and os.name == "nt" and patch.is_file()
                                          and (os.getenv("AI_TRADING_AUTOMATION_DATA_DIR")
                                               or os.getenv("INVESTMENT_AUTO_DATA_DIR")))
        if use_dpapi and not patch.is_file():
            raise ValueError("Desk credential source is DPAPI but its DSH profile patch is missing")

        self._directory = tempfile.TemporaryDirectory(prefix="ata-desk-work-")
        directory = Path(self._directory.name)
        env = {**os.environ, "DSH_HOME": str(self.home), "DSH_TELEMETRY_DISABLED": "1",
               "DSH_PERMISSION_MODE": "read-only", "ATA_DESK_TASK_FILE": str(directory / "tasks.json"),
               "INVESTMENT_ENGINE_URL": self.engine_url, "ATA_ACCESS_TOKEN": self.token,
               "AI_TRADING_AUTOMATION_APP_DIR": str(self.app_dir)}
        for key in ("ATA_AUTONOMOUS_ROUND", "IA_AUTONOMOUS_ROUND", "NODE_OPTIONS", "DSH_TOOLS_MODE"):
            env.pop(key, None)
        command = [str(self.node), str(self.dsh), "--profile", self.profile]
        if use_dpapi:
            command.extend(["--patch", str(patch)])
        elif source == "environment":
            # With the file credential service mounted, the official model
            # provider consults it instead of the launch environment.
            command.extend(["--patch", str(self.app_dir / ENVIRONMENT_CREDENTIALS_PATCH)])
        self._process = subprocess.Popen(
            command, env=env, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt", **hidden_subprocess_kwargs(),
        )

    def _send(self, payload):
        directory = Path(self._directory.name)
        pending = directory / "tasks.json.tmp"
        pending.write_text(encode(payload), encoding="utf-8")
        pending.replace(directory / "tasks.json.next")

    def _wait(self, name, deadline, stopped):
        path = Path(self._directory.name) / name
        next_cancel_check = 0.0
        while True:
            tick = time.monotonic()
            if tick >= next_cancel_check:
                if stopped():
                    raise InterruptedError("DSH role host cancelled")
                next_cancel_check = tick + 0.25
            if path.is_file():
                return path
            if self._process.poll() is not None:
                raise ChildProcessError(f"DSH role host exited with code {self._process.returncode}")
            if tick >= deadline:
                raise TimeoutError("DSH role host startup timed out" if name.endswith(".ready")
                                   else "DSH role batch timed out")
            time.sleep(0.05)

    def dispatch(self, cycle_id, tasks, *, timeout, stopped):
        started = time.monotonic()
        deadline = started + timeout
        startup = None
        roles = {}
        error = ""
        try:
            if stopped():
                raise InterruptedError("DSH role host cancelled")
            if self._process is not None and self._process.poll() is not None:
                self.close()
            if self._process is None:
                self._launch()
                self._wait("tasks.json.ready", deadline, stopped)
                startup = time.monotonic() - started
            self._send({"cycle_id": cycle_id, "tasks": tasks})
            reply = self._wait("tasks.json.reply", deadline, stopped)
            while True:
                try:
                    roles = {row["task_id"]: row for row in json.loads(reply.read_text(encoding="utf-8"))}
                    reply.unlink()
                    break
                except PermissionError as failure:
                    if stopped():
                        raise InterruptedError("DSH role host cancelled") from failure
                    if time.monotonic() >= deadline:
                        raise TimeoutError("DSH role host reply stayed locked") from failure
                    time.sleep(0.05)
        except (TimeoutError, ChildProcessError) as failure:
            error = str(failure)
            self.close()
        return TurnResult(error=error, seconds=time.monotonic() - started, roles=roles, startup_seconds=startup)

    def close(self):
        process, directory = self._process, self._directory
        self._process = None
        self._directory = None
        try:
            if process is not None:
                # EOF also tells the DSH host to exit if the engine itself dies.
                process.stdin.close()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    stop_process_tree(process)
                    process.wait(timeout=15)
        finally:
            if directory is not None:
                directory.cleanup()
