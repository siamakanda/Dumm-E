#!/usr/bin/env bash
# Dumm-E CLI launcher (Linux/macOS). Mirrors run.bat:
#   ./run.sh                     -> interactive control panel
#   ./run.sh --run-scheduled     -> headless hourly worker (systemd timer / cron)
#   ./run.sh --status            -> worker health, then exit
set -uo pipefail
cd "$(dirname "$0")"

PY=python3
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi

if ! "$PY" --version >/dev/null 2>&1; then
  echo "Python 3.11 or newer was not found on this PC." >&2
  echo "Install it, then run:  pip install -r requirements.txt" >&2
  exit 1
fi

if ! "$PY" -c "import pandas, openpyxl, requests, dotenv" >/dev/null 2>&1; then
  echo "Some dependencies are missing. Run this once in this folder:" >&2
  echo "    pip install -r requirements.txt" >&2
  exit 1
fi

if [ "${1:-}" = "--run-scheduled" ]; then
  mkdir -p logs
  # Keep the log from growing without bound: rotate once past ~1 MB.
  if [ -f logs/scheduler.log ] && [ "$(wc -c < logs/scheduler.log)" -gt 1048576 ]; then
    mv -f logs/scheduler.log logs/scheduler.log.1
  fi
  exec "$PY" dumm_e.py --run-scheduled >> logs/scheduler.log 2>&1
fi

exec "$PY" dumm_e.py "$@"
