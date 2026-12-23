#!/usr/bin/env bash
# Deploy/restart the Dumm-E dashboard web + continuous worker and verify both are healthy.
# Usage: ./deploy.sh [--install-units] [--pull] [--test] [--no-restart]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd -P)"
cd "$ROOT"

PY="python3"
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi
SERVICE_USER="${SERVICE_USER:-dumme}"
SERVICE_GROUP="${SERVICE_GROUP:-$SERVICE_USER}"

INSTALL_UNITS=0
DO_PULL=0
RUN_TESTS=0
NO_RESTART=0
PULLED=0
PREV_REV=""

usage() {
  echo "usage: ./deploy.sh [--install-units] [--pull] [--test] [--no-restart]" >&2
}

for arg in "$@"; do
  case "$arg" in
    --install-units) INSTALL_UNITS=1 ;;
    --pull) DO_PULL=1 ;;
    --test) RUN_TESTS=1 ;;
    --no-restart) NO_RESTART=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

# Serialize concurrent deploys (release lock automatically when the script exits).
LOCK_FILE="${TMPDIR:-/tmp}/dumm-e-deploy.lock"
exec 9>"$LOCK_FILE"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || { echo "another deploy is already running" >&2; exit 1; }
fi

log() { printf '[deploy] %s\n' "$*"; }

restart_services() {
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    systemctl restart dumm-e-web.service dumm-e-worker.service
  else
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    systemctl --user restart dumm-e-web dumm-e-worker
  fi
}

rollback_on_failure() {
  local code=$?
  if [ "$code" -ne 0 ] && [ "$PULLED" = "1" ] && [ -n "$PREV_REV" ]; then
    log "Deploy failed after pulling $PREV_REV; rolling code back and restarting services"
    git reset --hard "$PREV_REV" >/dev/null 2>&1 || true
    if [ "$NO_RESTART" != "1" ]; then
      restart_services >/dev/null 2>&1 || true
    fi
  fi
  exit "$code"
}
trap rollback_on_failure EXIT

if [ "$INSTALL_UNITS" = "1" ]; then
  if [ "$(id -u)" != "0" ]; then
    echo "--install-units must run as root (writes /etc/systemd/system)" >&2
    exit 1
  fi
  if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    echo "service user '$SERVICE_USER' does not exist" >&2
    exit 1
  fi
  if [ ! -x "$ROOT/.venv/bin/python" ]; then
    echo "missing virtualenv at $ROOT/.venv (create it and install requirements.txt first)" >&2
    exit 1
  fi
  log "installing systemd units for $ROOT (user $SERVICE_USER)"
  for dir in "$ROOT/data" "$ROOT/logs" "$ROOT/inbox" /var/lib/dumm-e; do
    install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$dir"
  done
  render_unit() {
    local source="$1" target="$2"
    sed -e "s#/opt/dumm-e#$ROOT#g" \
        -e "s#^User=dumme\$#User=$SERVICE_USER#" \
        -e "s#^Group=dumme\$#Group=$SERVICE_GROUP#" \
        -e "s#HOME=/var/lib/dumm-e#HOME=/var/lib/dumm-e#" \
        "$source" > "$target"
    chmod 0644 "$target"
  }
  render_unit deploy/dumm-e-web.service /etc/systemd/system/dumm-e-web.service
  render_unit deploy/dumm-e-worker.service /etc/systemd/system/dumm-e-worker.service
  render_unit deploy/dumm-e-backup.service /etc/systemd/system/dumm-e-backup.service
  render_unit deploy/dumm-e-backup.timer /etc/systemd/system/dumm-e-backup.timer
  if [ -d /etc/logrotate.d ]; then
    sed -e "s#/opt/dumm-e#$ROOT#g" deploy/logrotate-dumm-e > /etc/logrotate.d/dumm-e
    chmod 0644 /etc/logrotate.d/dumm-e
  fi
  systemctl daemon-reload
  systemctl enable dumm-e-web.service dumm-e-worker.service >/dev/null
  systemctl enable --now dumm-e-backup.timer >/dev/null
fi

if [ "$DO_PULL" = "1" ]; then
  if [ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null || true)" ]; then
    echo "--pull requires a clean git working tree" >&2
    exit 1
  fi
  PREV_REV="$(git -C "$ROOT" rev-parse HEAD)"
  log "pulling latest main (previous $PREV_REV)"
  git -C "$ROOT" pull --ff-only
  PULLED=1
fi

if [ "$RUN_TESTS" = "1" ]; then
  log "running test suite"
  "$PY" -m pytest -q
fi

if [ "$NO_RESTART" != "1" ]; then
  log "applying database migrations"
  "$PY" -c 'import db; conn = db.connect(); conn.close(); print("schema ok")'
fi

if [ "$NO_RESTART" != "1" ]; then
  log "restarting dumm-e-web and dumm-e-worker"
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    systemctl enable dumm-e-web.service dumm-e-worker.service >/dev/null 2>&1 || true
  fi
  restart_services
fi

if ! "$PY" - <<'PY'
import json
import time
import urllib.request

deadline = time.time() + 30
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
  tail -n 30 "$ROOT/logs/web.log" >&2 2>/dev/null || true
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    systemctl --no-pager status dumm-e-web.service dumm-e-worker.service >&2 || true
  fi
  exit 1
fi

if [ -f /etc/systemd/system/dumm-e-web.service ]; then
  if ! systemctl is-active --quiet dumm-e-web.service || ! systemctl is-active --quiet dumm-e-worker.service; then
    echo "Dumm-E systemd services are not both active:" >&2
    systemctl --no-pager status dumm-e-web.service dumm-e-worker.service >&2 || true
    exit 1
  fi
fi

if ! "$PY" dumm_e.py --status; then
  echo "Dumm-E --status check failed" >&2
  exit 1
fi

log "Dumm-E web + worker running and healthy"
