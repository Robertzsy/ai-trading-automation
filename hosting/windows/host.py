"""Host the installed investment-web profile with its own engine, worker and data."""

import argparse
import base64
import ctypes
from ctypes import wintypes
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import yaml


def own_child_processes():
    """Windows closes the job's last handle on exit, including a forced task stop."""
    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("process_limit", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                    ("memory_limits_and_peaks", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())
    # The unshared, non-inheritable handle intentionally lives until process exit.


def initialize(home, root):
    """Publish the initial data directory atomically. Existing accounts are never reseeded."""
    marker = ".ata-hosted"
    if home.exists():
        if not (home / marker).is_file():
            raise RuntimeError(f"An existing directory is in use. Choose a fresh data directory: {home}")
        return
    home.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home.parent) as temp:
        stage = Path(temp) / "new"
        config_dir = stage / "config"
        config_dir.mkdir(parents=True)
        config = yaml.safe_load((root / "config/config.yaml").read_text(encoding="utf-8-sig"))
        config.setdefault("ui", {})["language"] = "en"
        config.setdefault("research", {})["output_language"] = "follow-ui"
        automation = config["autonomous"]
        automation.update(enabled=False, auto_execute=False, operation_mode="manual")
        automation["dsh_bridge"]["dsh_home"] = str(home)
        (config_dir / "config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        profile = stage / "profiles/investment-web"
        profile.mkdir(parents=True)
        (profile / "cordis.patch.yml").write_text("- id: locale\n  config:\n    preference: en\n", encoding="utf-8")

        accounts = {}
        for market, symbol, name, qty, price in [
            ("us", "MSFT", "Microsoft", 20, 400),
            ("hk", "00700", "Tencent Holdings", 100, 360),
            ("cn", "600519", "Kweichow Moutai", 100, 1400),
            ("etf", "510300", "CSI 300 ETF", 1000, 4),
        ]:
            stamp = "2026-09-30"
            holding = dict(code=symbol, name=name, market=market, shares=qty, quantity=qty,
                           costPrice=price, cost=price, lastPrice=price, lastPriceAt=stamp,
                           lots=[dict(shares=qty, acquired_date=stamp, price=price)])
            trade = dict(code=symbol, action="BUY", price=price, shares=qty, amount=price*qty,
                         date=stamp, note="Illustrative opening position")
            accounts[market] = dict(totalCapital=500000, cash=500000-price*qty, holdings=[holding], tradeHistory=[trade])
        portfolio = dict(version=2, multiMarket=True, accounts=accounts, fxRates=dict(USD_CNY=7.2, HKD_CNY=0.92))
        data = stage / "runtime/data"
        data.mkdir(parents=True)
        (data / "portfolio.json").write_text(json.dumps(portfolio, indent=2), encoding="utf-8")
        reports = stage / "runtime/reports"
        reports.mkdir()
        file = "2026-09-30-us-example.md"
        report = ("# Example: reviewing a paper position\n\nIllustrative opening snapshot, 30 September 2026. "
                  "The US paper account contains 20 MSFT shares at an assumed USD 400 per share and USD 492,000 in cash. "
                  "The holding represents 1.6% of this market account.\n\n"
                  "## Risk review\n\nA 10% decline at these fixed inputs would reduce equity by USD 800. "
                  "This illustration uses synthetic opening prices. No model or order produced this report.\n")
        (reports / file).write_text(report, encoding="utf-8")
        row = dict(cycle_id="demo-us-opening", label="Illustrative opening snapshot", market="us",
                   status="completed", symbols=["MSFT"], generated_at=stamp, report_file=file,
                   report_bytes=(reports / file).stat().st_size)
        (reports / "index.json").write_text(json.dumps([row]), encoding="utf-8")
        (stage / marker).write_text("1\n", encoding="ascii")
        stage.rename(home)


def stop_tree(process):
    if process.poll() is None:
        subprocess.run(["taskkill", "/pid", str(process.pid), "/t", "/f"], capture_output=True, timeout=30)
        process.wait(timeout=10)


def wait_for_engine(process, url, token):
    http = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Engine exited during startup. Check its console output.")
        try:
            req = Request(url + "/api/locale", headers={"X-ATA-Token": token})
            with http.open(req, timeout=2) as response:
                if json.load(response).get("ok"):
                    return
        except (URLError, OSError):
            time.sleep(0.5)
    raise RuntimeError("Engine did not become ready within two minutes.")


def serve(args, root, home, entry):
    from engine.secret_store import dpapi_protect
    from engine.atomic_write import write_text_atomic
    node = root / "node/node.exe"
    app = root / "app"
    cli = app / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    patch = app / "profiles/patches/dpapi-credentials.yml"
    for path in (node, cli, patch):
        if not path.is_file():
            raise FileNotFoundError(path)
    if args.engine_port == args.port:
        raise ValueError("The web and engine ports must differ.")
    for port in (args.port, args.engine_port):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    initialize(home, root)
    token = secrets.token_urlsafe(32)
    url = f"http://127.0.0.1:{args.engine_port}"
    env = dict(os.environ, DSH_HOME=str(home), AI_TRADING_AUTOMATION_DATA_DIR=str(home),
               CONFIG_PATH=str(home / "config/config.yaml"), AI_TRADING_AUTOMATION_ROOT=str(root),
               AI_TRADING_AUTOMATION_APP_DIR=str(app), INVESTMENT_ENGINE_APP_DIR=str(app),
               INVESTMENT_ENGINE_URL=url, INVESTMENT_API_HOST="127.0.0.1", INVESTMENT_API_PORT=str(args.engine_port),
               ATA_ACCESS_TOKEN=token, IA_ACCESS_TOKEN=token, DSH_TELEMETRY_DISABLED="1",
               DSH_PERMISSION_MODE="danger-full-access", PYTHONNOUSERSITE="1", PYTHONUTF8="1")
    env["PATH"] = str(node.parent) + os.pathsep + env.get("PATH", "")
    web_args = [str(node), str(cli), "--profile", "investment-web", "--patch", str(patch)]
    web_cwd = root
    if args.public_host:
        web_args.extend(["--patch", str(Path(__file__).with_name("public-origin.yml").resolve())])
    # DSH forwards everything after the first Web option to the Web profile.
    # All launcher overlays must precede TLS and the other profile options.
    if env.get("ATA_PUBLIC_VISITOR") == "1":
        env["DSH_PERMISSION_MODE"] = "read-only"
        web_cwd = home / "workspace"
        web_cwd.mkdir(exist_ok=True)
        if env.get("DEEPSEEK_API_KEY"):
            # This is the individual visit's expiring relay token. The native
            # provider reads a mounted credential service before process env.
            from engine.secret_store import save_secret
            save_secret("DEEPSEEK_API_KEY", env["DEEPSEEK_API_KEY"])
        web_args.extend(["--tls-cert", env["ATA_VISITOR_TLS_CERT"], "--tls-key", env["ATA_VISITOR_TLS_KEY"]])
    web_args.extend(["--no-open", "--host", "127.0.0.1", "--port", str(args.port)])
    authority = args.public_host or f"127.0.0.1:{args.port}"
    if args.public_host:
        web_args.extend(["--public-url", f"https://{authority}/", "--trusted-host", authority])
    with ExitStack() as cleanup:
        def start(argv, cwd=root, **kwargs):
            child = subprocess.Popen(argv, cwd=cwd, env=env, **kwargs)
            cleanup.callback(stop_tree, child)
            return child

        engine_cmd = [sys.executable, "-s", "-m", "engine.main"]
        api = start([*engine_cmd, "serve"])
        wait_for_engine(api, url, token)
        worker = start([*engine_cmd, "run"])
        web = start(web_args, cwd=web_cwd, stdout=subprocess.PIPE, encoding="utf-8", errors="replace")
        ready = threading.Event()

        def observe():
            for line in web.stdout:
                match = re.search(r"dsh web:\s+(https?://\S+)", line)
                if match:
                    link = match.group(1)
                    parts = urlsplit(link)
                    if (parts.hostname in {"localhost", "127.0.0.1"} and parts.port == args.port and not args.public_host
                            or parts.netloc == authority) and parse_qs(parts.query).get("token"):
                        write_text_atomic(entry, base64.b64encode(dpapi_protect(link.encode("utf-8"))).decode("ascii"))
                        ready.set()
                        print("Original Web app ready. Run Open-Hosted.cmd under this Windows account to sign in.", flush=True)
                elif "token=" not in line:
                    print(line.rstrip(), flush=True)

        entry.unlink(missing_ok=True)
        cleanup.callback(entry.unlink, missing_ok=True)
        threading.Thread(target=observe, daemon=True).start()
        deadline = time.monotonic() + 150
        while all(child.poll() is None for child in (api, web, worker)):
            if not ready.is_set() and time.monotonic() >= deadline:
                raise RuntimeError("The Web app did not publish its login URL. See the startup console.")
            time.sleep(1)
        raise RuntimeError("A hosted process exited. See the startup console and restart the host.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "AiTradingAutomation-Hosted")
    parser.add_argument("--app-root", type=Path, default=Path(sys.executable).resolve().parents[1],
                        help="Installed application directory containing app, engine and node")
    parser.add_argument("--port", type=int, default=4567)
    parser.add_argument("--engine-port", type=int, default=8790)
    parser.add_argument("--public-host", help="Exact DNS name of the authenticated HTTPS gateway")
    parser.add_argument("--open", action="store_true", help="Open the authenticated URL in this user's browser")
    parser.add_argument("--copy-link", action="store_true", help="Copy the current login URL to this user's clipboard")
    args = parser.parse_args()
    if args.public_host and not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}", args.public_host):
        parser.error("Use a DNS hostname without a scheme, port or path.")
    root = args.app_root.resolve()
    sys.path.insert(0, str(root))
    from engine.runtime_lock import ProcessLease
    from engine.secret_store import dpapi_unprotect
    home = args.data_dir.resolve()
    entry = home / "runtime/hosted-login.dpapi"
    if args.open or args.copy_link:
        if not entry.is_file():
            raise RuntimeError("Start the host first and wait for the ready message.")
        link = dpapi_unprotect(base64.b64decode(entry.read_bytes())).decode("utf-8")
        if args.copy_link:
            subprocess.run(["clip.exe"], input=link.encode("utf-16le"), check=True)
        else:
            os.startfile(link)
        return
    with ProcessLease(home.with_name(home.name + ".host.lock")):
        own_child_processes()
        serve(args, root, home, entry)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
