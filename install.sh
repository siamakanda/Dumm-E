#!/usr/bin/env bash
# Dumm-E CLI installer (Linux/macOS). Mirrors install.bat:
#   ./install.sh           -> install the continuous worker service (scheduler.py)
#   ./install.sh remove    -> remove it
set -euo pipefail
cd "$(dirname "$0")"

PY=python3
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi

if [ "${1:-}" = "remove" ]; then
  "$PY" scheduler.py remove
else
  "$PY" scheduler.py install
fi
