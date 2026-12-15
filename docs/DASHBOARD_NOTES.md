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

## D1 — queue, trunks, upload (built 2026-12-15)
- **Queue default filter:** shows all statuses (the plan suggested defaulting to attention
  statuses, but a freshly uploaded `received` job would then vanish from the queue); attention
  ordering still puts `needs_input`/`failed` first, then `ready_for_review`, then
  `scheduled`/`uploaded`, then the rest.
- **Upload whitelist:** `.csv` and `.xlsx` only for now; `.zip` stays CLI-only until the M7
  ingestion limits land.
- **Archive naming:** `data/archive/<yyyy>/<mm>/<sha256[:16]>_<safe-name>` (SHA-256 prefix per
  DASHBOARD_PLAN §4; full hash stored in `job_files.sha256`).
- **Duplicates:** same SHA-256 on a non-failed job prompts before re-upload; `failed` jobs do not
  block a retry.
- **Sync:** the web process only enqueues `sync_trunks`; the continuous worker performs the portal
  calls and writes `carriers`/`trunks`.

## D2 — job processing, Understood, Preview, Files, History (built 2026-12-15)
- **Job processing** runs in the continuous worker (`job_runner.process_job`), reusing the CLI's
  cleaner/mapper/validator with no prompts. Converted CSV(s) are stored under `ARCHIVE_DIR` and
  recorded as `job_files.role='converted'`; findings carry the converted file id and 0-based row
  refs. Re-running replaces converted files/findings rather than duplicating them.
- **Effective date/billing cycle:** CSV values win when present (date source `csv`); otherwise the
  job's own edited values (`operator`) or defaults (`default`, 12/6). Several distinct dates on a
  file stop in `needs_input` with the reason. Billing cycle still requires the operator's
  confirmation checkbox before approval (D4 enforces it).
- **Understood editing:** one form per job (pre-filled with all editable fields) rather than an
  HTMX swap per cell; saving sets source `operator`/confidence 1.0, logs `understood_saved`, and
  re-queues to `received` (added `ready_for_review → received` to the state table).
- **Preview:** converted CSV is streamed page-by-page; pages with a known total hint stop reading
  at the page boundary. 100k-row page read is well under 300 ms in tests.
- **Files/downloads:** CSVs are re-encoded through a formula-cell guard (`'` prefix) on download;
  xlsx files are served as attachments. `needs_input` reasons are stored in `failure_reason` too,
  not just `failed`.
- **Merge-vs-separate** for multi-file jobs is not wired into the UI yet; each file converts
  separately and the Preview tab offers a converted-file selector. Merge choice stays for D4.
- **Retry:** POST `/jobs/{id}/retry` accepts `failed`/`needs_input` → `received`; the status panel
  shows the button for `failed` jobs (`needs_input` uses the Understood form).

## D3 — rate diff against the switch's active deck (built 2026-12-15)
- **Computed in the worker**, right after conversion in the same tick (one portal session). The
  active deck comes from the trunk's `rate_deck_id`; `portal.get_deck_rows` was extended to fetch
  billing terms (`connect_fee`, `init_duration`, `increment`, `grace_time`) alongside the three
  rates so billing-term changes can be counted (missing terms in older/fake data are treated as
  unknown, not changed).
- **Classification:** one row per prefix (PK `job_id, prefix`): `new`, `removed`, `increase`,
  `decrease` (mixed column moves follow the sign of the total delta), `unchanged`, or
  `unchanged_rate_changed_terms`. `pct_inter` is `(new-old)/old*100` to 2 decimals as text (NULL
  for new/removed/zero-old). `counts_json` also carries `prefix_count`, `active_prefix_count`, and
  `terms_changed`; averages per rate column are stored in `avg_change_pct_json`.
- **Unavailable vs no deck:** an exception reading the active deck stores `{unavailable: true,
  error}` and the Diff tab shows a red approval-blocking banner. A trunk with no assigned deck is a
  valid comparison where every prefix is new.
- **Full-vs-Delta banner** uses the converted deck's total `prefix_count` against
  `active_prefix_count` and `PREFIX_COUNT_FULL_WARN`; approval-time acknowledgement arrives in D4.
- **CSV guard:** the formula-injection guard now lives in `csvsafe.py` and is shared by the
  run-log export, file downloads and `diff.csv`.
- **100k rows:** diff query sort/filter stays under 300 ms in tests (indexed by
  `(job_id, change)` + PK `(job_id, prefix)`); the page renders 100 rows at a time.
