"""Foreground launch commands for the Linux systemd units."""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from engine.atomic_write import write_text_atomic
from engine.paths import APP_ROOT
from engine.server_mode import ENVIRONMENT_CREDENTIALS_PATCH, SERVER_TOOLS_PATCH

_APP = APP_ROOT / "app"
_CREDENTIALS = ("ATA_ACCESS_TOKEN", "DEEPSEEK_API_KEY", "NOTIFY_WEBHOOK_URL")
_WEB_URL_PREFIX = "dsh web: "
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def _port(env: dict[str, str], name: str, default: int) -> int:
    value = env.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 0 < int(value) < 65536:
        raise ValueError(f"{name} must be a TCP port from 1 to 65535")
    return int(value)


def service_environment() -> dict[str, str]:
    env = dict(os.environ)
    state_dir = env.get("STATE_DIRECTORY") or env.get("AI_TRADING_AUTOMATION_DATA_DIR")
    if not state_dir:
        raise ValueError("Set STATE_DIRECTORY or AI_TRADING_AUTOMATION_DATA_DIR to a persistent directory")
    state = Path(state_dir).expanduser().resolve()
    if state == APP_ROOT:
        raise ValueError("The service data directory must be separate from the application root")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    api_port = _port(env, "INVESTMENT_API_PORT", 8790)
    web_port = _port(env, "ATA_WEB_PORT", 4567)
    if api_port == web_port:
        raise ValueError("INVESTMENT_API_PORT and ATA_WEB_PORT must be different")

    credential_dir = env.get("CREDENTIALS_DIRECTORY")
    for name in _CREDENTIALS:
        if credential_dir:
            # systemd prefixes the files from LoadCredential=ata:<directory>.
            file = Path(credential_dir) / f"ata_{name}"
            env[name] = file.read_text(encoding="utf-8").strip() if file.is_file() else ""
        else:
            env[name] = env.get(name, "").strip()
    token = env["ATA_ACCESS_TOKEN"]
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("The Linux service requires a nonempty ASCII ATA_ACCESS_TOKEN credential")

    env.update(
        ATA_SERVER_MODE="1",
        AI_TRADING_AUTOMATION_DATA_DIR=str(state),
        AI_TRADING_AUTOMATION_ROOT=str(APP_ROOT),
        AI_TRADING_AUTOMATION_APP_DIR=str(_APP),
        INVESTMENT_ENGINE_APP_DIR=str(_APP),
        HOME=str(state),
        XDG_CACHE_HOME=str(state / "cache"),
        CONFIG_PATH=str(state / "config" / "config.yaml"),
        DSH_HOME=str(state),
        DSH_PERMISSION_MODE="read-only",
        DSH_TELEMETRY_DISABLED="1",
        INVESTMENT_API_HOST="127.0.0.1",
        INVESTMENT_API_PORT=str(api_port),
        INVESTMENT_ENGINE_URL=f"http://127.0.0.1:{api_port}",
        ATA_WEB_PORT=str(web_port),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        NO_COLOR="1",
    )
    return env


def _wait_for_engine(env: dict[str, str]) -> None:
    req = Request(env["INVESTMENT_ENGINE_URL"] + "/api/health",
                  headers={"X-ATA-Token": env["ATA_ACCESS_TOKEN"]})
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        try:
            with opener.open(req, timeout=2) as response:
                if response.status == 200:
                    return
        except (URLError, TimeoutError):
            pass
        time.sleep(0.25)
    raise RuntimeError("The loopback engine health check did not pass")


def _web_command(env: dict[str, str]) -> list[str]:
    command = ["node", str(_APP / "node_modules/@deepseek-ai/dsh/lib/bin.js"), "--profile", "investment-web"]
    for patch in (ENVIRONMENT_CREDENTIALS_PATCH, SERVER_TOOLS_PATCH, "profiles/patches/linux-server-web.yml"):
        command.extend(["--patch", str(_APP / patch)])
    command.extend(["--no-open", "--host", "127.0.0.1", "--port", env["ATA_WEB_PORT"]])
    trusted_host = env.get("ATA_WEB_TRUSTED_HOST", "").strip().lower()
    if trusted_host:
        if len(trusted_host) > 253 or not re.fullmatch(rf"(?:{_DNS_LABEL}\.)+{_DNS_LABEL}", trusted_host):
            raise ValueError("ATA_WEB_TRUSTED_HOST must be one fully qualified hostname")
        command.extend(["--trusted-host", trusted_host])
    return command


def _web(env: dict[str, str]) -> int:
    command = _web_command(env)
    origin = f"http://127.0.0.1:{env['ATA_WEB_PORT']}"
    state = Path(env["DSH_HOME"])
    ready = Path(env.get("RUNTIME_DIRECTORY") or state / "runtime") / "web.url"
    ready.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ready.unlink(missing_ok=True)
    _wait_for_engine(env)
    web_env = {**env, "ATA_WEB_BROWSER_SESSION_FILE": str(state / ".web-browser-session.json")}

    with subprocess.Popen(command, env=web_env, cwd=state, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace", start_new_session=True) as child:
        try:
            for line in child.stdout:
                candidate = line.strip().removeprefix(_WEB_URL_PREFIX)
                if candidate != line.strip():
                    url = urlsplit(candidate)
                    if (f"{url.scheme}://{url.netloc}" != origin or url.path != "/"
                            or not parse_qs(url.query).get("token")):
                        raise RuntimeError("Unexpected DSH Web sign-in URL")
                    write_text_atomic(ready, candidate + "\n")
                    print(f"DSH Web ready at {origin} (sign-in URL in {ready})", flush=True)
                    continue
                for name in _CREDENTIALS:
                    if env[name]:
                        line = line.replace(env[name], "[redacted]")
                print(line, end="", flush=True)
            return child.wait()
        except KeyboardInterrupt:
            return 0
        finally:
            ready.unlink(missing_ok=True)
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait()


def _interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("engine", "engine-ready", "web", "scheduler"))
    service = parser.parse_args().service
    if not sys.platform.startswith("linux"):
        parser.error("This launcher targets Linux")
    os.umask(0o077)
    try:
        env = service_environment()
        if service == "engine-ready":
            _wait_for_engine(env)
            return 0
        if service == "web":
            signal.signal(signal.SIGTERM, _interrupt)
            return _web(env)
        if service == "scheduler":
            _wait_for_engine(env)
        command = "serve" if service == "engine" else "run"
        os.chdir(APP_ROOT)
        os.execve(sys.executable, [sys.executable, "-m", "engine.main", command], env)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Linux service: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
