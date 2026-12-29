"""Run a research process with cancellation of its owned child tree."""
from __future__ import annotations

import os
import signal
import subprocess
import time

from engine.subprocess_utils import hidden_subprocess_kwargs


def stop_process_tree(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, timeout=15, **hidden_subprocess_kwargs())
    else:
        os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        process.kill()


def run_headless(command, *, cycle_id, timeout, env, capture_output=True, cancel_requested=None, **kwargs):
    from engine import analysis_runs
    from engine.trading.control import load_state

    def stopped():
        if load_state().get("kill_switch"):
            if cancel_requested is None and analysis_runs.get(cycle_id):
                analysis_runs.cancel(cycle_id, reason="紧急停止 / Emergency stop")
            return True
        return cancel_requested() if cancel_requested is not None else analysis_runs.is_cancelled(cycle_id)

    if stopped():
        raise InterruptedError("Research cancelled before launch")
    if os.name != "nt":
        kwargs["start_new_session"] = True
    monitor = None
    if (os.name == "posix" and env.get("ATA_SERVER_MODE") == "1"
            and env.get("ATA_AUTONOMOUS_ROUND") == "1" and cycle_id):
        from engine.worker_memory import WorkerMonitor
        monitor = WorkerMonitor(analysis_runs._cycle_id(cycle_id))
        monitor.sample()
        env = dict(env, ATA_MEMORY_LOG=str(monitor.path.with_suffix(".node.jsonl")))
        if "--max-old-space-size" not in env.get("NODE_OPTIONS", ""):
            env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "")+" --max-old-space-size=448").strip()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **kwargs)
    deadline = time.monotonic() + timeout
    partial_out = partial_err = None
    try:
        while True:
            if monitor:
                monitor.sample(process.pid)
            if stopped():
                raise InterruptedError("Research process tree cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout, output=partial_out, stderr=partial_err)
            try:
                out, err = process.communicate(timeout=min(1, remaining))
                return subprocess.CompletedProcess(command, process.returncode, out, err)
            except subprocess.TimeoutExpired as error:
                partial_out, partial_err = error.output, error.stderr
    finally:
        if process.poll() is None:
            stop_process_tree(process)
        process.communicate(timeout=15)
