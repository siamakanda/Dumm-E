# Dumm-E Dashboard — implementation notes

Companion to `DASHBOARD_PLAN.md` and `PROJECT_PLAN.md`. Records the adaptation decisions and the
answers to `DASHBOARD_PLAN.md` §12.

## How this repo adapts the plan
- The dashboard lives beside the existing flat modules (`cleaner.py`, `mapper.py`, `validator.py`,
  `diff.py`, `publish.py`, `worker.py`, ...) instead of a `dummy/` package rename.
- The dashboard store (`db.py`) shares `data/dumm_e.db` with the assignments queue. `assignments.py`
  keeps its `PRAGMA user_version` migration; `db.py` tracks numbered SQL files in
  `migrations/` via a `schema_migrations` table, so the two coexist.
- The existing `assignments` table remains the schedule/queue store; the dashboard's `commands`
  table is the web→worker channel for operations (`sync_trunks`, `rollback`, later `retry_job`).
- On Linux the hourly one-shot timer is replaced by a continuous `dumm-e-worker.service`
  (`dumm_e.py --worker`, default tick 15 s) that also writes the DB heartbeat. Windows keeps the
  Task Scheduler path. The TUI/tray session-lock gate stays Windows-only.

## Open decisions (DASHBOARD_PLAN §12)
1. **Preview storage:** stream the converted CSV by byte offsets; switch to a table only if
   pagination proves too slow.
2. **Queue polling:** 10 s default poll (configurable later).
3. **Typed confirmation:** `ROLLBACK` for rollback, `REPLACE` for replacing a pending schedule.
4. **Timezone:** UTC only in v1; no local-time hint.
5. **"Operator" in the audit log:** the single configured `WEB_USERNAME`.

## D0 foundation (built 2026-12-15)
- Store: `settings`, `carriers`, `carrier_domains`, `trunks`, `jobs`, `job_files`, `job_events`,
  `commands`, `job_diff_summary`, `job_diff_rows`, `job_validation_findings`.
- State machine in `jobs.py`; command queue in `commands.py`; heartbeat + system facts in
  `health.py`; continuous worker in `daemon.py`; `sync_trunks`/`rollback` command handlers;
  carrier/trunk directory sync in `directory.py`.
- Web shell (`webapp/`): FastAPI + Jinja2 + vendored HTMX, single-operator scrypt login,
  signed session cookie, per-session CSRF (header + form field), login throttle (5/15 min),
  security headers (CSP etc.), `/healthz`, `/system` (heartbeat pill + stale-worker banner),
  error pages. `python dumm_e.py --hash-password` generates `WEB_PASSWORD_HASH`.
