"""Read-only Linux telemetry for the server's owned worker process group."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from engine.paths import runtime_dir


def available():
    info = {line.split(":")[0]: int(line.split()[1]) // 1024
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith(("MemAvailable:", "SwapFree:"))}
    try:
        pressure = Path("/proc/pressure/memory").read_text().splitlines()[0]
        info["pressure10"] = float(pressure.split()[1].split("=")[1])
    except (OSError, IndexError, ValueError):
        pass
    return info


def process_group_kib(group):
    total = 0
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")",1)[-1].split()
            if int(fields[2]) == group:
                total += int(fields[21]) * 4  # Ubuntu x86_64 uses 4 KiB pages
        except (OSError, IndexError, ValueError):
            continue
    return total


class WorkerMonitor:
    def __init__(self, cycle):
        self.cycle = cycle
        self.next = self.peak = 0
        self.path = runtime_dir() / "research-memory" / f"{cycle}.jsonl"

    def sample(self, pid=None, force=False):
        if not force and time.monotonic() < self.next:
            return
        self.next = time.monotonic() + 5
        try:
            current = process_group_kib(pid)//1024 if pid else 0
            self.peak = max(current, self.peak)
            info = dict(at=datetime.now(timezone.utc).isoformat(), worker_mib=current, peak_mib=self.peak,
                        pid=pid, **available())
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(info)+"\n")
        except (OSError, ValueError):
            pass
