# Dumm-E — carrier rate-deck converter, dashboard and continuous worker

Dumm-E converts a carrier's rate-deck files (CSV / XLSX / ZIP) into the SBC switch template,
validates them, uploads them as a rate deck on the switch portal, and optionally schedules or
performs trunk activation. A small FastAPI/HTMX dashboard adds review, approval, activation,
rollback, learning and audit workflows for a team of 2–3 **Admin** and **Operator** users.

**Core flow:** upload files → review the converted deck and rate diff → publish and verify →
activate now or on schedule → verify by reading the trunk back.

The portal is live billing infrastructure. A run stops before writing anything when conversion
fails validation, never creates a second deck with an existing name, and never activates a deck
without an explicit operator decision. Test uploads and assignments only on **BTCL TNT TRUNK**.

## Requirements and install

- Linux with Python 3.11+
- systemd for the continuous worker and nightly backup timer
- SQLite (bundled with Python)

Production install:

```bash
cd /opt/dumm-e
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.lock      # production Python 3.14, fully pinned closure
cp .env.example .env                 # fill in portal credentials and dashboard secrets
```

Development and tests:

```bash
pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
```

`requirements.txt` contains direct runtime packages with exact pins for the supported Python
versions. `requirements.lock` is the fully pinned production dependency closure for Python 3.14;
refresh it whenever `requirements.txt` or the production Python version changes.
`requirements-dev.txt` adds pytest, pytest-xdist, pytest-cov, ruff, mypy and httpx2 for the
offline test suite. The suite never
contacts the live portal; `tests/conftest.py` redirects persistent paths to a temporary directory.
Dependabot checks pip and GitHub Actions updates weekly/monthly.

## Configuration

`.env.example` documents every setting. The important ones:

| Setting | Purpose |
|---|---|
| `PORTAL_BASE_URL`, `PORTAL_USERNAME`, `PORTAL_PASSWORD` | switch portal access |
| `WEB_SECRET_KEY` | random session-signing secret; required by the web app |
| `WEB_USERNAME`, `WEB_PASSWORD_HASH` | initial Admin seed while the `users` table is empty |
| `WEB_HOST`, `WEB_PORT`, `WEB_COOKIE_SECURE` | dashboard listener and cookie policy |
| `HEALTHCHECK_PING_URL` | optional external heartbeat monitor URL (e.g. Healthchecks.io) pinged by the worker |
| `HEALTHCHECK_INTERVAL_SECONDS` | heartbeat ping cadence (default 60) |
| `MAX_UPLOAD_MB` | upload size cap (default 50 MB) |
| `DIFF_DETAIL_RETENTION_DAYS` | age out per-prefix diff rows for finished tasks (default 3; summary kept) |
| `BACKUP_KEEP` | SQLite snapshots retained (default 3) |
| `ARCHIVE_RETENTION_DAYS` | `--cleanup-archive` cutoff for unreferenced files (default 180) |
| `ARCHIVE_FILE_RETENTION_DAYS` | remove archived task files after a task is active/rolled back (default 14; metadata kept; 0 disables) |
| `ARCHIVED_TASK_RETENTION_DAYS` | `--cleanup-archived-tasks` cutoff (default 30; 0 disables) |

Generate a password hash with:

```bash
python dumm_e.py --hash-password
```

## Dashboard

Run the web app under uvicorn (the production units in `deploy/` do this):

```bash
.venv/bin/python -m uvicorn webapp.app:app --host 127.0.0.1 --port 8000
```

The first login uses the `.env` Admin only while the `users` table is empty. After that, Admins
manage accounts under **Settings → Users** and can add or disable users, change roles, reset
passwords and remove accounts. The roles are **Admin** (workflow plus user/notification settings)
and **Operator** (workflow only). At least one active Admin must remain; changing a password or
disabling an account invalidates that user's other sessions. Account changes are audited.

Settings is split into focused pages under `/settings`: **Overview** (System Health, Portal API
health, Portal & Trunks), **Users** (Admin), **Notifications** (Admin), **Mappings** (`/learning`),
**Audit** (`/audit`), **Diagnostics** (Admin) and **My account** (own password). Old `/system`
links redirect to `/settings`.

Normal workflow:

1. **Upload a Deck** — choose trunk, optional billing cycle and effective date; upload starts
   processing once. Later input edits require explicit Reprocess.
2. **Review Deck** (`/jobs/{id}/review`) — validation findings, inline Rate Comparison with filters and
   pagination, warnings and **Approve & Start Publishing**. Reference tabs are Rate Chart (uploaded deck
   vs active-deck comparison when the diff is available, with combined band-count bars and cumulative coverage lines),
   Preview, mapping (only when needed), Files and History.
3. **Activate** (`/jobs/{id}/activate`) — publishing progress and verification after approval,
   Retry publish on failure, then **Activate now** or schedule a UTC date/time. Also shows the
   current schedule with change/cancel, live deck and rollback, or reschedule after an activation
   failure.

**Edit** (`/jobs/{id}/upload`) is an optional utility page reached from Review Deck (or
directly when input is required). It is the single place to edit trunk, effective date, billing
cycle, merge setting and column mapping, and to start/reprocess processing; it is not a separate
workflow step.
5. **Rollback** — restores the trunk's previous deck. The rolled-back deck is deleted only when
   Dumm-E created it and no trunk still references it.

Deleting a local-only task never touches the switch. Discarding an uploaded or scheduled task
queues a worker command that may delete the unactivated deck under the same ownership/reference
checks. Active tasks can be archived; archived terminal tasks older than the retention window can
be removed locally with `--cleanup-archived-tasks --yes`. The switch deck and its ownership ledger
are never touched by that cleanup.

### CSV template

Exactly these columns, in this order:

```text
prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date
```

Validation errors block upload: header mismatch, missing columns, empty deck, bad/duplicate prefix,
bad/empty/non-numeric rate, invalid init/increment, connect fee or grace time, formula injection,
and unparseable effective date. Warnings (non-NANPA-looking prefix, missing/partial/past date,
high rate, low deck coverage) are shown and must be acknowledged interactively before approval;
approving always publishes the deck as a full replacement and queues creation, upload and
verification on the switch. Activation is chosen on the Activate step.

## CLI

`./run.sh` opens the control panel. Useful direct commands:

| Command | Purpose |
|---|---|
| `python dumm_e.py --worker` | continuous dashboard worker (normally run by systemd) |
| `python dumm_e.py --status [--json]` | worker, heartbeat and portal health probe |
| `python dumm_e.py --test-worker` | read-only self-check of unit, heartbeat, queue and portal login |
| `./install.sh` / `./install.sh remove` | install/remove the systemd user worker service |
| `python dumm_e.py --install-scheduler` / `--remove-scheduler` | same operations as explicit flags |
| `python dumm_e.py --check-portal` | read-only portal API contract probe |
| `python dumm_e.py --self-test` | scratch deck round trip on BTCL TNT TRUNK only |
| `python dumm_e.py --backup-db` | verified SQLite online backup |
| `python dumm_e.py --verify-latest-backup` | validate the newest backup |
| `python dumm_e.py --restore-db PATH --yes` | restore a backup (stop writers first) |
| `python dumm_e.py --cleanup-archive [--yes]` | remove old unreferenced archive files |
| `python dumm_e.py --cleanup-archived-tasks [--yes]` | remove old archived tasks locally |
| `python dumm_e.py --cleanup-terminal-files [--yes]` | remove archived files of old active/rolled-back tasks (metadata kept) |
| `python dumm_e.py --prune-decks [--yes]` | dry-run/apply Dumm-E-owned switch deck retention |
| `python dumm_e.py --timing-report` | summarize `logs/timings.jsonl` |
| `python dumm_e.py --list-assignments` | list queued assignments |
| `python dumm_e.py --cancel-assignment ID` | cancel a pending assignment |

Interactive conversion flags (`--trunk`, `--effective-date`, `--billing-cycle`, `--merge` /
`--no-merge`, `--assign-date`, `--assign-time`, `--assign-now`, `--no-assign`, `--dry-run`,
`--no-diff`) are documented in `python dumm_e.py --help`.

## Worker and systemd

Linux + systemd is the only supported supervisor. There is no Windows Task Scheduler, tray app or
cron mode. `--worker` is the only automatic worker mode; `scheduler.py` is a thin facade over
`systemd_timer.py`.

The user service runs `dumm_e.py --worker` continuously, ticking about every 15 seconds, writes a
heartbeat to SQLite, assigns due work, runs queued commands and sends notifications. A user service
stops at logout unless lingering is enabled on the server:

```bash
loginctl enable-linger "$USER"
./install.sh
systemctl --user status dumm-e-worker.service
```

`deploy/` contains hardened system units for the production VPS (`dumm-e-web.service`,
`dumm-e-worker.service`, `dumm-e-backup.service` + timer) plus nginx and logrotate configuration.

Production routine update (single command):

```bash
sudo /opt/dumm-e/deploy.sh --pull
```

It ignores untracked files, requires tracked files to be clean, pulls `main` as the service user,
backs up the SQLite database, installs `requirements.lock` only when requirements changed, applies
migrations as the service user, restarts both services, waits for `/healthz`, runs `--status`,
and reverts the code revision and restarts the previous release if deployment fails. The
pre-deploy database backup is kept for manual restore.

Other modes: `./deploy.sh` deploys the current checkout, `./deploy.sh --status` prints a read-only
production health report, `--test` runs the test suite before restarting, `--no-restart` skips the
backup/migration/restart phase, and `--install-units` renders the units and enables them as root.

Worker health has two layers:

- **systemd** — installed, enabled, active and lingering state (`--status`, `--test-worker`).
- **Portal contract health** — an authenticated read-only canary checks the portal API on startup,
  on an interval and before scheduled activations. Definitive contract failures pause mutating
  worker operations, show a dashboard banner and send transition-only email alerts. Recovery is
  reported when checks pass again.

External monitoring is deliberately separate, since a dead worker cannot send its own alert:

- Point an external HTTPS uptime check at `/healthz` (public, returns `{"status":"ok"}`).
- Or set `HEALTHCHECK_PING_URL` to a Healthchecks.io-style heartbeat URL; the worker pings it
  from a background thread every `HEALTHCHECK_INTERVAL_SECONDS` and the provider alerts when
  pings stop. Pings are best-effort and never block worker ticks.

## Data, retention and backups

Runtime state is git-ignored:

| Path | Contents |
|---|---|
| `data/dumm_e.db` | SQLite store: jobs, diffs, commands, assignments, learning, users, health |
| `data/archive/` | uploaded source files and converted decks |
| `data/backups/` | SQLite snapshots and audit-log tarballs |
| `data/diff_cache/` | cached active-deck rows for rate diffs |
| `data/*.jsonl` | deck responses, operations and admin audit logs |
| `logs/` | worker/web/timing JSONL and plain service logs |

SQLite stores a summary for every rate diff permanently. The large per-prefix diff table is kept
while a task is being reviewed and for 3 days after it becomes `active` or `rolled_back`
(`DIFF_DETAIL_RETENTION_DAYS`), then aged out; the Diff tab explains that detail aged out while the
summary remains. The worker also removes archived originals/converted files 14 days after a task
becomes `active` or `rolled_back` (`ARCHIVE_FILE_RETENTION_DAYS`); the task row, diff summary,
validation findings and audit history stay, and shared files are never touched. Use
`--cleanup-terminal-files` for a dry-run or `--cleanup-terminal-files --yes` to apply that file
cleanup immediately.

Nightly backups use SQLite's online backup API and retain 3 snapshots by default (`BACKUP_KEEP`).
A restore first validates the snapshot, refuses while services look live unless `--force` is
passed, and keeps a rotating pre-restore safety copy. Stop `dumm-e-web.service` and
`dumm-e-worker.service` before restoring, then start them again.

## Architecture

```
dumm_e.py / webapp/            CLI + FastAPI/HTMX dashboard
  ├── pipeline.py              convert_files(): read → billing → map → merge → validate → stamp → write
  │     ├── cleaner.py         CSV / XLSX / ZIP parsing
  │     ├── mapper.py          carrier columns → SBC template
  │     ├── validator.py       errors, warnings and issue codes
  │     └── diff.py            rate delta vs the active deck
  ├── portal.py                the only module that knows portal URLs / HTTP contract
  ├── job_runner.py            worker conversion + validation findings
  ├── diff_runner.py           background diff + active-deck cache
  ├── job_publisher.py         publish, upload, verify, schedule activation
  ├── worker.py / daemon.py    assignments, rollback, continuous worker tick
  ├── jobs.py / db.py          state machines, migrations, SQLite
  ├── retention.py             local archive/task cleanup
  ├── deck_retention.py        owned switch-deck retention
  ├── notify.py                email/webhook outbox + alerts
  ├── scheduler.py / systemd_timer.py / worker_check.py   systemd worker supervision
  └── backup.py                SQLite backup / verify / restore
```

Key modules:

- `portal.py` is the only place that builds portal endpoint URLs. Every response is
  schema-validated and failures are classified for contract health.
- `jobs.py` owns job statuses and transitions. Status names stay stable; labels are a UI concern.
- `job_runner.py` resolves mappings from saved job mapping → carrier profile → global learned
  column aliases → built-in aliases. Column-name aliases are global across trunks; rate-scale and
  currency transforms remain carrier/profile-scoped so a value transform is never applied globally.
- `uploads.py` stages uploads under `data/archive/<yyyy>/<mm>/` and rejects unsafe or unsupported
  files before processing.
- `webapp/security.py` implements scrypt password hashing, user accounts/roles, login throttling,
  CSRF, CSP and security headers.
- `portal_health.py` persists per-endpoint canary state and decides when mutating operations pause.

See [docs/portal-api.md](docs/portal-api.md) for portal contract notes and
[CHANGELOG.md](CHANGELOG.md) for release history.

## Tests

```bash
python -m pytest -q -n auto
python -m ruff check .
python -m mypy
python scripts/check_lock.py
```

Add `--cov --cov-report=term` to pytest for a coverage report.

`pytest-xdist` is in `requirements-dev.txt`; `-n auto` runs the suite across local CPUs
(omit it for a single-process run). The suite is offline: portal access is mocked, runtime paths
are redirected to `tmp_path`, and tests cover conversion, validation, rate diffs, job workflow,
publish/activation/rollback, portal contract health, notifications, backups, retention,
multi-user auth/roles, security and UI routes.

## Repository layout

```
dumm_e.py, *.py      CLI, conversion, worker, persistence and web support modules
cli_*.py             CLI maintenance commands, status checks and interactive control panel
jsonl_log.py         shared structured JSONL log rotation, locking and reading
webapp/              FastAPI routes, auth/security, Jinja templates, vendored HTMX/CSS/JS
migrations/          numbered SQL migrations (001–016)
deploy/              hardened systemd units, nginx and logrotate examples
docs/                screenshots and portal API notes
tests/               offline pytest suite and carrier fixtures
CHANGELOG.md         release history
requirements.txt     runtime dependencies
requirements-dev.txt test/lint dependencies
run.sh, install.sh   Linux CLI launcher and systemd user-service installer
deploy.sh            deploy/restart/health check for the VPS units
.env / .env.example  local secrets (git-ignored) and documented settings
```

Safety rules in short: never guess an unknown layout or trunk, never duplicate a deck name, never
activate without explicit approval, never delete a switch deck unless Dumm-E owns it and no trunk
references it, and never print or commit secrets.
