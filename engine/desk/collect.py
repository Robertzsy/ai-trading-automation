"""Entrypoint for the desk's cancellable data collector."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

from .data import build_snapshot, data_version
from .store import encode, now


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, list):
        return [_finite(item) for item in value]
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    return value


def main():
    request, output = map(Path, sys.argv[1:])
    snapshot = _finite(build_snapshot(**json.loads(request.read_text(encoding="utf-8"))))
    snapshot["cutoff_at"] = snapshot.get("cutoff_at") or now()
    snapshot["data_version"] = data_version({key: value for key, value in snapshot.items()
                                            if key not in ("quality", "data_version")})
    output.write_text(encode(snapshot), encoding="utf-8")


if __name__ == "__main__":
    main()
