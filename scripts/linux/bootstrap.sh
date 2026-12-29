#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
cd -- "$root"

if [[ $(uname -s) != Linux ]] || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "A Linux host with Python 3.11+ and the Python venv module is required." >&2
    exit 1
fi
if ! node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit((major === 22 && minor >= 19) || major >= 24 ? 0 : 1)'; then
    echo "Node.js 22.19+ on the 22.x line, or Node.js 24+, is required." >&2
    exit 1
fi

python3 -m venv .venv
.venv/bin/python -m pip install --disable-pip-version-check -r requirements-lock.txt
.venv/bin/python -m pip check
npm --prefix app ci --no-audit --no-fund
