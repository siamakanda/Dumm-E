#!/usr/bin/env bash
# Dumm-E CLI launcher (Linux):
#   ./run.sh              -> interactive control panel
#   ./run.sh --status     -> worker health, then exit
#   ./run.sh --worker     -> continuous worker in the foreground (normally systemd)
set -uo pipefail
cd "$(dirname "$0")"

PY=python3
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi

if ! "$PY" --version >/dev/null 2>&1; then
  echo "Python 3.11 or newer was not found on this host." >&2
  echo "Install it, then run:  pip install -r requirements.txt" >&2
  exit 1
fi

if ! "$PY" -c "import pandas, openpyxl, requests, dotenv, fastapi, uvicorn, jinja2" >/dev/null 2>&1; then
  echo "Some dependencies are missing. Run this once in this folder:" >&2
  echo "    pip install -r requirements.txt" >&2
  exit 1
fi

exec "$PY" dumm_e.py "$@"
