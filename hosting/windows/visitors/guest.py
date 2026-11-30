"""Entry point run by Task Scheduler as the visitor's own standard Windows user."""
import argparse
import base64
import ctypes
import http.client
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit


def account_environment(home, descriptor):
    allowed = ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT", "PROGRAMDATA",
               "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "TEMP", "TMP",
               "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOMEDRIVE", "HOMEPATH",
               "USERNAME", "USERDOMAIN", "COMPUTERNAME", "PROCESSOR_ARCHITECTURE",
               "NUMBER_OF_PROCESSORS")
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    system = Path(os.environ["SystemRoot"]) / "System32"
    env.update(PATH=os.pathsep.join(map(str, (system, system.parent, system / "WindowsPowerShell/v1.0"))),
               DSH_HOME=str(home), PYTHONNOUSERSITE="1", PYTHONUTF8="1",
               AI_TRADING_AUTOMATION_DATA_DIR=str(home), ATA_PUBLIC_VISITOR="1")
    if descriptor.get("modelRelay"):
        relay = f'http://127.0.0.1:{descriptor["controlPort"]}/anthropic'
        env.update(DEEPSEEK_API_KEY=descriptor["ticket"], DEEPSEEK_BASE_URL=relay,
                   DEEPSEEK_SEARCH_BASE_URL=relay + "/v1")
    return env


def run(descriptor, home):
    root = Path(descriptor["appRoot"])
    scripts = Path(__file__).resolve().parent
    sys.path.insert(0, str(scripts.parent))
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(scripts))
    import host
    from examples import seed
    import yaml
    from engine.secret_store import dpapi_unprotect

    # Only initialize from the shipped product defaults. No shared user data,
    # credentials, live sessions or writable plugin trees are used as templates.
    host.initialize(home, root)
    seed(home, scripts / "examples")
    config_file = home / "config/config.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    config["manager_agent"]["usage_limits"].update(request_limit=16, total_token_limit=80000)
    config.setdefault("screening", {}).setdefault("storage", {})["backend"] = "json"
    config_file.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    env = account_environment(home, descriptor)
    prefix = Path(descriptor["certPrefix"])
    env.update(ATA_VISITOR_TLS_CERT=str(prefix.with_suffix(".pem")), ATA_VISITOR_TLS_KEY=str(prefix.with_suffix(".key")))
    port = descriptor["webPort"]
    authority = descriptor["publicHost"]
    with (home / 'visitor-host.log').open('ab') as log:
        process = subprocess.Popen([sys.executable, "-s", "-B", "-u", str(scripts.parent / "host.py"),
                                "--app-root", str(root), "--data-dir", str(home), "--port", str(port),
                                "--engine-port", str(descriptor["enginePort"]), "--public-host", authority],
                                   env=env, cwd=home, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        entry = home / "runtime/hosted-login.dpapi"
        deadline = time.monotonic() + 170
        while not entry.is_file():
            if process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Private workspace did not start")
            time.sleep(.3)
        link = dpapi_unprotect(base64.b64decode(entry.read_bytes())).decode("utf-8")
        parts = urlsplit(link)
        if (parts.scheme != "https" or parts.netloc != authority
                or parts.path not in {"", "/"} or not parse_qs(parts.query).get("token")):
            raise RuntimeError("Unexpected private workspace login address")
        ctx = ssl.create_default_context(cafile=env["ATA_VISITOR_TLS_CERT"])
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=8, context=ctx)
        try:
            conn.request("GET", "/?" + parts.query, headers={"Host": authority})
            response = conn.getresponse()
            cookie = response.getheader("Set-Cookie", "").split(";", 1)[0]
            if response.status != 303 or not cookie:
                raise RuntimeError("Private workspace authentication did not complete")
        finally:
            conn.close()
        channel = http.client.HTTPConnection("127.0.0.1", descriptor["controlPort"], timeout=8)
        try:
            channel.request("POST", "/ready", body=json.dumps({"cookie": cookie}),
                            headers={"Authorization": "Bearer " + descriptor["ticket"], "Content-Type": "application/json"})
            if channel.getresponse().status != 204:
                raise RuntimeError("Lease expired before workspace became ready")
        finally:
            channel.close()
        process.wait()
        raise RuntimeError("Private workspace host exited")
    except Exception:
        try:
            failed = http.client.HTTPConnection('127.0.0.1', descriptor['controlPort'], timeout=2)
            failed.request('POST', '/failed', headers={'Authorization': 'Bearer ' + descriptor['ticket']})
            failed.getresponse().read()
            failed.close()
        except OSError:
            pass
        raise
    finally:
        if process.poll() is None:
            # host.py owns a Windows job with kill-on-close for all descendants.
            process.kill()
            process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("descriptor", type=Path)
    args = parser.parse_args()
    config = json.loads(args.descriptor.read_text(encoding="utf-8-sig"))
    username = ctypes.create_unicode_buffer(257)
    length = ctypes.c_ulong(len(username))
    if not ctypes.windll.advapi32.GetUserNameW(username, ctypes.byref(length)):
        raise ctypes.WinError()
    if username.value.lower() != 'atv' + config['id'][:16] or ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError("Expected the limited identity assigned to this visit")
    # The two known legacy targets must be inaccessible under the guest token.
    # Open handles only. No application configuration or credentials are read.
    for rel in ('run-host.cmd', 'data/config/config.yaml'):
        try:
            with (Path(config['legacyRoot']) / rel).open('rb'):
                pass
        except PermissionError:
            continue
        raise RuntimeError("Private operator files are accessible to the visitor")
    # No caller-controlled home in the public task. The OS created this fresh
    # account and protects its profile from other visitor identities.
    private = Path(os.environ["LOCALAPPDATA"]) / "ATA-Visit"
    private.mkdir()
    # Protect even installations whose Users profile template was customized.
    principal = os.environ["COMPUTERNAME"] + "\\" + username.value
    acl = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
    subprocess.run([str(acl), str(private), "/inheritance:r", "/grant:r",
                    principal + ":(OI)(CI)F", "*S-1-5-18:(OI)(CI)F",
                    "*S-1-5-32-544:(OI)(CI)F"], check=True, capture_output=True)
    home = private / "home"
    return run(config, home)


if __name__ == "__main__":
    sys.exit(main())
