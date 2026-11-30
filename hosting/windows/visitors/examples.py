"""Install the two already-published example reports into a fresh visitor home."""
import argparse
import hashlib
import json
from pathlib import Path


# Hashes are over published UTF-8 text with LF line endings.
EXAMPLES = {
    "20261011-us-manual-639b9f8c": (
        "us", "US equity research", ["MU", "NBIS", "IREN", "SNDK"],
        "0e018f99caaf4379826818e9dc32f91fdc96e0fa6282ad296cdd615f50130345"),
    "20261011-hk-ui-test-20261011-7d2f5265": (
        "hk", "Hong Kong equity research", ["00700"],
        "3382f64643fb197ae242fa94f94201b41f58986a1e63cfb1bba93e749596f17f"),
}


def checked_text(path, digest):
    value = path.read_text(encoding="utf-8-sig")
    if hashlib.sha256(value.encode()).hexdigest() != digest:
        raise ValueError(f"Published example checksum mismatch: {path.name}")
    return value


def snapshot(reports, destination):
    index = json.loads((reports / "index.json").read_text(encoding="utf-8-sig"))
    destination.mkdir(parents=True, exist_ok=True)
    for cycle, (_, _, _, digest) in EXAMPLES.items():
        matches = [item["report_file"] for item in index if item.get("cycle_id") == cycle]
        if len(matches) != 1:
            raise ValueError(f"Expected one published example: {cycle}")
        source = (reports / matches[0]).resolve(strict=True)
        if source.parent != reports.resolve() or source.suffix.lower() != ".md":
            raise ValueError("Invalid example report path")
        (destination / (cycle + ".md")).write_bytes(checked_text(source, digest).encode())


def seed(home, examples):
    if not examples.is_dir():
        return  # Development smoke installs can use just the synthetic opening report.
    reports = home / "runtime/reports"
    runs = home / "runtime/analysis_runs"
    runs.mkdir(exist_ok=True)
    index_path = reports / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for cycle, (market, label, symbols, digest) in EXAMPLES.items():
        filename = cycle + ".md"
        body = checked_text(examples / filename, digest).encode()
        (reports / filename).write_bytes(body)
        row = dict(cycle_id=cycle, market=market, label=label, symbols=symbols,
                   status="completed", generated_at="2026-10-11", report_file=filename,
                   report_bytes=len(body))
        index.append(row)
        record = {**row, "version": 1, "current_stage": "completed", "submit": False,
                  "started_at": "2026-10-11", "updated_at": "2026-10-11",
                  "completed_at": "2026-10-11", "report": {"file": filename}}
        (runs / (cycle + ".json")).write_text(json.dumps(record), encoding="utf-8")
    index_path.write_text(json.dumps(index), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("reports", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    snapshot(args.reports, args.destination)
