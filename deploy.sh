#!/usr/bin/env bash
# Restart the Dumm-E dashboard web + continuous worker and verify they are healthy.
# Usage: ./deploy.sh [--no-restart]
set -euo pipefail
cd "$(dirname "$0")"

PY=python3
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi

if [ "${1:-}" != "--no-restart" ]; then
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    systemctl restart dumm-e-web dumm-e-worker
  else
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    systemctl --user restart dumm-e-web dumm-e-worker
  fi
fi

if ! "$PY" - <<'PY'
import json
import time
import urllib.request

deadline = time.time() + 25
while time.time() < deadline:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=2) as response:
            if json.loads(response.read().decode("utf-8")).get("status") == "ok":
                raise SystemExit(0)
    except Exception:
        pass
    time.sleep(1)
raise SystemExit(1)
PY
then
  echo "Dumm-E web health check failed; recent log:" >&2
  tail -n 30 logs/web.log >&2 2>/dev/null || true
  exit 1
fi

"$PY" dumm_e.py --status
echo "Dumm-E web + worker restarted and healthy"
