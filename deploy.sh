#!/usr/bin/env bash
# Deploy/restart the Dumm-E dashboard web + continuous worker and verify both are healthy.
# Usage: ./deploy.sh [--pull] [--test] [--status] [--install-units] [--no-restart]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd -P)"
cd "$ROOT"

PY="python3"
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi
SERVICE_USER="${SERVICE_USER:-dumme}"
SERVICE_GROUP="${SERVICE_GROUP:-$SERVICE_USER}"
SERVICE_HOME="${SERVICE_HOME:-/var/lib/dumm-e}"

INSTALL_UNITS=0
DO_PULL=0
RUN_TESTS=0
NO_RESTART=0
STATUS_ONLY=0
PULLED=0
DEPS_CHANGED=0
PREV_REV=""

usage() {
  echo "usage: ./deploy.sh [--pull] [--test] [--status] [--install-units] [--no-restart]" >&2
}

for arg in "$@"; do
  case "$arg" in
    --install-units) INSTALL_UNITS=1 ;;
    --pull) DO_PULL=1 ;;
    --test) RUN_TESTS=1 ;;
    --status) STATUS_ONLY=1 ;;
    --no-restart) NO_RESTART=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

log() { printf '[deploy] %s\n' "$*"; }

run_as_user() {
  local user="$1"
  shift
  if [ "$(id -un)" = "$user" ]; then
    env HOME="$SERVICE_HOME" "$@"
  elif [ "$(id -u)" = "0" ] && command -v runuser >/dev/null 2>&1; then
    runuser -u "$user" -- env HOME="$SERVICE_HOME" "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo -u "$user" -H env HOME="$SERVICE_HOME" "$@"
  else
    echo "cannot run as $user (need root/runuser or sudo)" >&2
    return 1
  fi
}

run_python() { run_as_user "$SERVICE_USER" "$ROOT/.venv/bin/python" "$@"; }
run_pip() { run_as_user "$SERVICE_USER" "$ROOT/.venv/bin/pip" "$@"; }
run_git() { run_as_user "$SERVICE_USER" git -c safe.directory="$ROOT" -C "$ROOT" "$@"; }

restart_services() {
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    systemctl restart dumm-e-web.service dumm-e-worker.service
  else
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    systemctl --user restart dumm-e-web dumm-e-worker
  fi
}

print_status() {
  log "Production status for $ROOT"
  echo "Commit: $(run_git log -1 --oneline 2>/dev/null || echo unknown)"
  echo "Branch: $(run_git status -sb 2>/dev/null | head -n 1 || echo unknown)"
  if [ -f /etc/systemd/system/dumm-e-web.service ]; then
    for unit in dumm-e-web.service dumm-e-worker.service dumm-e-backup.timer; do
      printf '%-24s %s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
    done
  else
    for unit in dumm-e-web dumm-e-worker; do
      printf '%-24s %s\n' "$unit" "$(systemctl --user is-active "$unit" 2>/dev/null || true)"
    done
  fi
  if [ -x "$ROOT/.venv/bin/python" ] && [ -f "$ROOT/.env" ]; then
    (cd "$ROOT" && "$PY" dumm_e.py --status) || true
  fi
}

rollback_on_failure() {
  local code=$?
  if [ "$code" -ne 0 ] && [ "$PULLED" = "1" ] && [ -n "$PREV_REV" ]; then
    log "Deploy failed after pulling $PREV_REV; rolling back code and restarting services"
    run_git reset --hard "$PREV_REV" >/dev/null 2>&1 || true
    if [ "$DEPS_CHANGED" = "1" ]; then
      log "Restoring dependencies from $PREV_REV"
      run_pip install -r "$ROOT/requirements.lock" >/dev/null 2>&1 || true
    fi
    if [ "$NO_RESTART" != "1" ]; then
      restart_services >/dev/null 2>&1 || true
    fi
    log "Code rollback complete. Pre-deploy database backup, if created, is retained."
  fi
  exit "$code"
}

# Serialize concurrent deploys (release lock automatically when this script exits).
LOCK_FILE="${TMPDIR:-/tmp}/dumm-e-deploy.lock"
exec 9>"$LOCK_FILE"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || { echo "another deploy is already running" >&2; exit 1; }
fi

if [ "$STATUS_ONLY" = "1" ]; then
  print_status
  exit 0
fi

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
        -e "s#^HOME=/var/lib/dumm-e#HOME=/var/lib/dumm-e#" \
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
  if [ -n "$(run_git status --porcelain --untracked-files=no 2>/dev/null || true)" ]; then
    echo "--pull requires a clean tracked working tree (untracked files are ignored)" >&2
    exit 1
  fi
  PREV_REV="$(run_git rev-parse HEAD 2>/dev/null || true)"
  log "pulling latest main (previous ${PREV_REV:-unknown})"
  run_git pull --ff-only origin main
  PULLED=1
  NEW_REV="$(run_git rev-parse HEAD)"
  if [ -n "$PREV_REV" ] && [ "$PREV_REV" != "$NEW_REV" ] && \
     run_git diff --name-only "$PREV_REV" "$NEW_REV" | grep -Eq '(^|/)requirements\.lock$|(^|/)requirements\.txt$'; then
    DEPS_CHANGED=1
  fi
  if [ "$DEPS_CHANGED" = "1" ]; then
    log "requirements changed; installing locked dependencies as $SERVICE_USER"
    run_pip install -r "$ROOT/requirements.lock"
  fi
fi

if [ "$RUN_TESTS" = "1" ]; then
  log "running test suite"
  run_python -m pytest -q
fi

if [ "$NO_RESTART" != "1" ]; then
  if [ -f "$ROOT/data/dumm_e.db" ]; then
    log "backing up SQLite database before migrations"
    run_python "$ROOT/dumm_e.py" --backup-db
  fi
  log "applying database migrations as $SERVICE_USER"
  run_python -c 'import db; conn = db.connect(); conn.close(); print("schema ok")'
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

if ! "$PY" "$ROOT/dumm_e.py" --status; then
  echo "Dumm-E --status check failed" >&2
  exit 1
fi

log "Dumm-E web + worker running and healthy"
