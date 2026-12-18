# Dumm-E Dashboard — implementation notes

Companion to `DASHBOARD_PLAN.md` and `PROJECT_PLAN.md`. Records the adaptation decisions and the
answers to `DASHBOARD_PLAN.md` §12.

> **Historical record:** entries below describe the state at each release. Where an older entry
> conflicts with a later one, the newest section wins; current workflow is summarized in README
> and `IMPLEMENTATION_STATUS.md` §2.29–2.31. The screenshots in `docs/screenshots/` were refreshed
> on 2026-12-16 for the dedicated Inputs/Review/Schedule/Rollback task pages.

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
  HTMX swap per cell; saving sets source `operator`/confidence 1.0 and logs `understood_saved`.
  (Re-queuing on save was superseded in 3.3.0: saves only store inputs; use explicit Start/Reprocess.)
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
  `active_prefix_count` and `PREFIX_COUNT_FULL_WARN`; approval requires the matching
  acknowledgement checkbox (added in D4).
- **CSV guard:** the formula-injection guard now lives in `csvsafe.py` and is shared by the
  run-log export, file downloads and `diff.csv`.
- **100k rows:** diff query sort/filter stays under 300 ms in tests (indexed by
  `(job_id, change)` + PK `(job_id, prefix)`); the page renders 100 rows at a time.

## D4 — approve/reject and worker publish/verify (built 2026-12-15)
- **Approval rules** live in `approvals.py` and are shared by the panel's blocker list and the POST
  handler: validation errors, unacknowledged warnings, deck type, billing-cycle confirmation,
  readable rate diff, Full-vs-Delta acknowledgement (when below threshold), effective date/trunk,
  converted rows. Invalid status → 409; rule failures → 400 with the blockers listed.
- **Reject** has no dedicated status in the PROJECT_PLAN state machine, so it moves the job to
  `failed` with `failure_reason = "Rejected: <reason>"` and a `rejected` audit event; Retry can
  still requeue it.
- **Deck name** uses the existing `domain.build_deck_name` convention `[Trunk] MM/DD/YYYY`
  (e.g. `BTCL TNT 02/02/2027`), not ISO.
- **Publishing** (`job_publisher.py`) reuses `operations.jsonl` intents keyed by deck name with
  `job_id` in the request: a pending intent (or matching `switch_deck_id`) reuses the existing deck;
  any other existing deck of that name is a `needs_input` collision. Returned-name mismatch also
  becomes `needs_input`. Upload errors, rejected rows, imported-count mismatch and switch deck
  `rate_count` mismatch all fail the job with a reason; LRN billing is always true. A resumed deck
  already holding the expected row count skips re-uploading.
- **No switch assignment** happens here; scheduling/activation/rollback is D5. Live tests used
  **BTCL TNT TRUNK** only and deleted the created deck afterwards (trunk left on #250).

## D5 — schedule, cancel, rollback, activation (built 2026-12-15)
- **Queue reuse:** the existing `assignments` table is the schedule store; it gained a nullable
  `job_id` (schema v3 migration) plus `schedule_job()` / `pending_for_trunk()`. CLI scheduling
  leaves `job_id` NULL and keeps working.
- **Replacement** happens in one transaction: pending rows on the trunk are cancelled and the new
  pending row created together (reusing a cancelled/failed row with the same deck/trunk/time is
  permitted; a DONE row at that tuple is refused). A running assignment always blocks. When a
  replaced pending row belonged to another dashboard job, that job moves `scheduled → uploaded`.
- **Times:** UTC only — date `YYYY-MM-DD` + time `HH:MM`, minimum lead 2 minutes, echo fragment
  rendered by HTMX on change. The panel shows the trunk's last-synced active deck; the worker
  records the real previous deck at activation time for rollback.
- **Cancel:** pending only; cancelling moves the job back to `uploaded`. A running/finished job
  returns 409.
- **Activation:** `worker._run_one` still verifies the deck and reads the trunk back (I6); when the
  assignment carries a `job_id`, it stores `previous_deck_id` on the job and moves
  `scheduled → active` with an `activated` audit event.
- **Rollback:** the web route writes one `commands` row (`kind='rollback'`, `job_id`, reason) after
  checking status `active`, non-empty reason and exact `ROLLBACK` confirmation; a pending/running
  rollback for the same job is refused (409) so double-clicks cannot enqueue twice. The worker
  resolves the job's assignment, runs `worker.rollback_job` (previous restored + readback
  verified), then moves the job `active → rolled_back`. Rollback refusal leaves the job `active`
  and fails the command.
- **System page:** now lists the latest 20 worker commands (kind/job/status/times) alongside the
  pending/running counts.

## D6 — learning, mapping editor, audit (built 2026-12-15)
- **Schema:** `migrations/002_learning.sql` adds `jobs.column_map_json`/`transforms_json`,
  `trunk_alias` (with CHECK carrier_id OR sender_domain) and `header_profile` (carrier_id NOT NULL;
  partial unique index on active carrier+fingerprint so saving a new profile retires the old one).
- **Header fingerprint:** SHA-256 of normalized headers (lowercase, underscores→spaces, collapsed
  whitespace) joined with `|`.
- **Conversion order** in `job_runner`: the job's own saved mapping, then the active
  `header_profile` for the trunk's carrier + headers, then built-in static aliases, then
  `needs_input` (reason mentions the Mapping tab). A job's own mapping keeps working even if the
  learned profile is later disabled; new files afterwards need mapping again.
- **Transforms:** `strip_currency` removes `$£€,`; `rate_scale` multiplies money columns with
  `Decimal` and emits plain text (no scientific notation). Applied to inter/intra/indeterminate and
  connect_fee; mapped billing cycle comes from mapped init_duration/increment columns (CSV source
  when uniform, else operator/default).
- **Scoping:** header profiles require a carrier (a carrier-less trunk can still save a job-only
  mapping but cannot remember it); aliases require a carrier or sender domain, enforced in both
  `learning.save_alias` and the schema CHECK. "Review needed" flags rows whose source job is
  `failed`/`rolled_back` while still active.
- **Mapping page:** one form with a dropdown per target (9 targets; prefix/inter_rate/intra_rate
  required), sample table of first 10 source rows, HTMX preview of first 5 converted rows on change,
  and a default-checked remember checkbox. Saving stores the job mapping, optionally creates the
  profile, logs `mapping_saved`, and re-queues.
- **Audit page:** `job_events` newest-first, filters job/actor/action/UTC date range (inclusive
  days), paginated 100/page; bad dates render an inline error instead of tracebacks.

## D8 — polish and hardening (built 2026-12-15)
- **Migration 003:** adds `reviewed_at`/`reviewed_by` to `header_profile` and `trunk_alias`.
  “Review needed” is only active rows whose source job is `failed`/`rolled_back` and not reviewed;
  the Learning page and the failed/rolled-back job page offer Keep / Disable. Toggle routes accept
  a safe local `next` redirect so the prompt returns to the job.
- **Aliases:** still stored/toggled (carrier or sender-domain scoped, CHECK prevents global), but
  labelled informational on Learning — uploads pick a trunk explicitly and there is no
  email/sender-domain ingestion path yet, so aliases do not auto-assign trunks.
- **Missed schedules:** `ASSIGN_MAX_LATENESS_HOURS` (default 24h). `worker.run_due` measures
  lateness against `COALESCE(next_attempt_at, run_at)`; older -> assignment marked `failed`,
  portal untouched, linked dashboard job returns `scheduled → uploaded` with a `missed_schedule`
  event, notification `assignment_missed`. Exactly at the limit still runs; retries use their
  retry time, not the original run_at.
- **Backups:** `backup.py` uses SQLite's online backup API, switches copies to DELETE journal
  mode (single file, no WAL sidecars), validates `integrity_check` + core tables, rotates
  `dumm_e-*.db` to `BACKUP_KEEP` (default 14). `restore_database` validates first, writes a
  `pre-restore-*.db` safety copy, clears target WAL/SHM, and atomically replaces via a temp file.
  CLI: `--backup-db`, `--verify-backup PATH`, `--restore-db PATH --yes`. `deploy/` carries a
  systemd user service/timer (03:00 UTC, Persistent). The VPS timer is installed and enabled;
  live backup/verify/restore round-trip completed with services stopped during restore.
- **Notifications:** `notify.send` supports `none`, `slack`, `discord`, generic `webhook` and
  `telegram`; best-effort (never raises), redacts Telegram token/URL from errors. Hooked on job
  publish failure, daemon processing failure, job rejection, final assignment failure, rollback
  success/refusal, missed schedule, and worker tick failure.
- **Structured logs:** `worker_log.emit` appends JSONL to `logs/worker.jsonl` with `ts`, `level`,
  `event`, `job_id` where relevant, plus status/error/request fields. Daemon `tick` emits
  `job_processed`, `job_diff`, `job_publish`, `command`, `assignment`; `run_forever` emits
  `tick_failed`. `/system` shows the latest 20 parsed records (malformed lines skipped).
- **Accessibility/mobile:** skip link (verified first Tab stop), `<main id="main-content">`,
  nav `aria-current`, color-scheme meta, select/textarea focus outlines, mobile 640px rules with
  44px controls and stacked filters, coarse-pointer targets, reduced-motion media query, HTMX
  loading class + focus error alerts after swap. 360px pages measured with no horizontal overflow;
  dark-mode capture; page-weight verified (HTML ≤ 13.7 KB, static 19.6 KB gzip, 9–13 ms server
  times). Full record: `docs/ACCESSIBILITY_CHECKLIST.md`; real captures in `docs/screenshots/`.
- **Verified live (2026-12-15):** migration 3 applied; backup/verify/restore round-trip; backup
  timer enabled and triggered; test job produced structured `job_processed`/`job_diff` lines with
  `job_id` and visible System page events; linked >25h-missed assignment failed without touching
  the switch (job back to `uploaded`, `missed_schedule` event, structured assignment log); test
  job and missed-schedule rows/files cleaned up. 1173 tests pass, ruff clean.

### Known limits (recorded for handover)
- D7 email/AI surfaces and M7/M9 backends are deliberately not built (CLI-first, no email/LLM).
- Trunk aliases are stored/scoped but informational until an ingestion path exists.
- Notifications are a single configured channel and best-effort (no retry queue).
- Nightly backup timer is installed as a systemd *user* timer; on Windows use Task Scheduler with
  `dumm_e.py --backup-db`; `pre-restore-*.db` safety copies are kept until removed manually.
- A real human screen-reader walkthrough (NVDA/VoiceOver) should be repeated before final
  acceptance; DOM labels/accessibility tree were reviewed via browser snapshot and tests.
- **3.0.0 closeout:** production target is the Linux VPS; Windows handover/verification is skipped
  for `main` (Windows scripts remain optional local desktop helpers).
- Missed schedules return linked dashboard jobs to `uploaded` (ready to reschedule) while the
  failed assignment row stays in `assignments` for audit; README documents the reschedule step.

## 3.0.1 hotfix — rate-limit-resilient rate diff (2026-12-15)
- **Cause:** portal caps `/rate-decks/{id}/rates` pages at 500 and limits that endpoint to
  120 requests/min per key. `PAGE_SIZE=200` required ~1,170 requests for active deck #247
  (233,990 rows), so diffs hit 429 and approval stayed blocked; repeated Save & re-queue
  compounded the request budget.
- **Fix:** page size 500 (portal max), request pacing 0.55s between page starts (~109/min),
  in-worker active-deck row cache (`DIFF_CACHE_SECONDS=300`, expired entries evicted),
  auto-retry for unavailable summaries (`DIFF_RETRY_SECONDS=60`, up to
  `DIFF_RETRY_ATTEMPTS=3`, attempts tracked in `job_diff_summary.counts`), and heartbeat
  writes during paging via `Portal.get_deck_rows(on_progress=...)`.
- **Live result:** job #15 diff computed successfully against deck #247; approval unblocked;
  worker heartbeat OK after deploy; `/healthz` 200.

## 3.0.2 polish — persistent cache, background diffs, smarter re-queue (2026-12-15)
- **Cache:** gzip-JSON snapshots per `(BASE_URL, deck_id)` in `data/diff_cache`; memory copy plus
  disk copy, 24h TTL, prune expired files, validate cached count against `get_deck_row_count`
  when the portal exposes it, ignore corrupt files. `clear_cache()` clears memory only.
- **Async diffs:** `DiffDispatcher` single daemon thread created by `run_forever`; `tick(...,
  diff_manager=...)` submits ready jobs (`queued` progress) and returns; completed results drain
  into the next tick's report/log events. Direct `tick()` (tests/legacy) remains synchronous.
  Progress and terminal state are shown on `_status.html` and `diff.html`; `/partial/status`
  keeps polling while queued/running (since superseded by minimal polling and task-content reload).
  `diff_runner` guards against saving a stale result if the job/convert files changed mid-fetch.
- **Re-queue:** understood save skips the `ready_for_review → received` transition when trunk,
  effective date and billing cycle are unchanged (confirmation-only edit); mapping save does the
  same for identical column_map/transforms. Both audit `requeued: false/true`.

## 3.0.3 gap closure — manual diff retry + portal session reuse (2026-12-15)
- **Retry diff:** Diff tab shows `Retry diff` for unavailable/failed diffs
  (`POST /jobs/{id}/diff/retry`). It verifies `ready_for_review` + converted files, clears
  summary/rows/progress, logs `diff_retry` with prior error/attempts, and redirects back; the
  worker's next tick recomputes without reconverting. Non-ready statuses → 409.
- **Login throttling + reuse:** `Portal.login()` retries 429 (numeric Retry-After or bounded
  exponential backoff, defaults 3 attempts / 2s backoff / 10s cap). `daemon.PortalSession` keeps
  a logged-in session per consumer (main loop, diff thread) across ticks; idle ticks never enter
  it; `Portal._request` still re-authenticates on 401; `run_forever` closes both on shutdown.
- Live scheduler verification on BTCL TNT TRUNK (87) preceded this patch: deck #257 scheduled
  21:15 UTC activated (readback #257, previous #250), rolled back to #250, deck deleted, job
  cleaned; an extra verification login hit the switch's sign-in throttle, motivating this fix.

## 3.0.4 gap closure — background conversion, retention, restore guard (2026-12-15)
- **Conversion:** `ConversionDispatcher` mirrors the diff dispatcher (single daemon thread,
  pending-set duplicate guard, drain in next tick); `job_runner` emits converting/validating
  progress with file position/total stored in `settings` (`job_progress:<id>`), shown in
  `_status.html`. `run_forever` owns/closes it; direct `tick()` remains synchronous for tests.
- **Retention:** `worker_log` size-rotates to `.1`; `deploy/logrotate-dumm-e` for systemd logs;
  `PRE_RESTORE_KEEP=5`; `retention.py --cleanup-archive` dry-run/`--yes` deletes only old
  unreferenced archive files and prunes empty dirs; references from `job_files` are protected.
- **Restore guard:** `backup.live_writers` checks recent heartbeat and local `WEB_HOST:WEB_PORT`
  listener; restore refuses (after `--yes`) unless `--force`; tests isolate `WEB_PORT=0`.

## 3.0.5 resilience — general 429 retry, cache signature/pre-warm, startup cleanup (2026-12-15)
- **Portal 429:** `_request` handles 429 for retry-safe methods (attempts = RETRY_ATTEMPTS) with
  shared `_retry_delay` (numeric Retry-After clamped by PORTAL_THROTTLE_MAX_WAIT_SECONDS or
  exponential backoff); skipped for `session/login` (login outer loop owns it) and unsafe POSTs.
- **Diff cache:** cache files are now dicts `{version:2, signature, rows}` (legacy list files
  supported); signature from `get_deck` (id/name/type/mode/currency/enabled/lrn_billing/
  effective_date/billing_cycle/rate_count/prefix_count/updated_at/modified_at). Validation
  compares signature + rate_count; fallback `get_deck_row_count` when no metadata method.
  `cache_converted_deck()` pre-warms rows from converted CSVs; `job_publisher._warm_cache` calls
  it on resumed and normal post-upload verification success.
- **Startup cleanup:** `run_forever` calls `cleanup_stale_worker_state()` before the loop:
  deletes queued/running progress settings keys, reclaims running commands with stale_after=0,
  logs `worker_started` structured event. Daemon threads are still daemon + 1s join; if killed
  mid-flight, next startup clears their progress and jobs remain eligible (`received` /
  `ready_for_review` with no summary) for resubmission.
- **CI:** `.github/workflows/test.yml` confirmed present; manual dispatch + timeout added.

## 3.1.0 — deck retention + timing telemetry (2026-12-16)
- **Switch deck pruning:** Dumm-E-owned ledger only (`deck_responses.jsonl` + jobs fallback);
  protected = currently assigned (rate/inbound) + pending/running assignments + non-terminal jobs
  (received/needs_input/ready_for_review/approved/scheduled/active); keep newest 4 Dumm-E decks
  per trunk; unmapped/ambiguous skipped; apply rechecks live assignments; dry-run default.
- **Local archive pruning:** per trunk keep newest 4 deck jobs + same protected statuses; deletes
  files only inside `ARCHIVE_DIR`, removes their `job_files` rows/findings, logs `files_pruned`.
- **Profiling:** `timing.py` writes `logs/timings.jsonl` (rotation `.1`), `--timing-report` and
  `/system` timing summary; instrumentation added to portal `_request`, job_runner stages,
  diff_runner stages, job_publisher upload/verify, dispatcher queue waits/total runs, worker tick.
  `docs/PERFORMANCE.md` summarizes measurements and guidance (keep Python/HTMX; optimize diff
  write/compare + conversion; React not recommended).

## 3.1.1 — export-first active-deck fetch (2026-12-16)
- `Portal.get_deck_rows` uses the switch's async CSV export: `POST /rate-decks/{id}/rates/export`
  (json `{}`) → poll `GET /jobs/{id}` until `state=done` → `GET /jobs/{id}/file`; CSV parsed with
  header aliases (spaces/underscores) into the same 8 fields, preserving rate text. Automatic
  fallback to paced pagination on any export failure. Export timeout/poll configurable.
  Timing records `portal export_deck_rows` with rows + export job id.

## 3.1.2 — UI smoothing (2026-12-16)
- **Chronological default:** queue sorts `newest` (created_at DESC, id DESC) by default; selector
  offers Oldest first / Needs attention first; filters+sort survive HTMX partial polling/pages.
- **No stale duplicate actions:** forms are hidden when status is not editable; action redirects
  use notices; validation responses preserve field/checkbox choices; blocker panels link to
  Understood/Diff. JS disables submit buttons and blocks repeat submits; error banners scroll into
  view/focus.
- **Live refresh (historical; superseded in 3.2/3.3):** this release used `HX-Refresh`; current
  polling uses minimal status updates, OOB next-task swaps, and idle-only task reloads.
- **CSS/JS:** `.notice` banner + disabled button styles; no inline scripts/styles.

## 3.1.3 — loading/background activity indicators (2026-12-16)
- **Top progress bar:** fixed 3px `#top-progress` + `.sr-only #global-status`; normal form
  submissions and non-background HTMX requests show it; `[data-bg-poll]` (job status, queue rows,
  activity pill) excluded; resets on error/pageshow.
- **Activity pill:** `health.background_activity` reads settings progress (`job_progress`,
  `diff_progress` queued/running), commands pending/running, received/approved job counts and
  worker heartbeat; `_activity.html` polls `/partial/activity` (5s `[canPoll()]` since 3.2.0) and shows spinner +
  labels or Worker idle/down.
- **Native progress bars:** job status panel has `<progress>` for conversion (value/max) and
  indeterminate for diff, with auto-update copy; queue next-action labels in-progress statuses.

## 3.2.0 — responsiveness, typing protection and page order (2026-12-16)
- **Polling rules:** status polls only for received, approved, ready-with-diff-pending, and
  active-with-rollback-pending; stable job pages render no poll attributes. Removed `HX-Refresh`
  and endless `page_status` polling. Status changes swap `#next-task` and `#job-status-badge` via
  OOB fragments (task tabs reload via `HX-Trigger: taskContentChanged` since 3.3.1).
- **Editing protection:** `canPoll()` pauses all background polls when the tab is hidden, an
  editable field is focused, or any form is dirty. Mapping/schedule previews are quiet requests and
  do not flash the top progress bar.
- **DB and health:** schema/WAL setup runs once per database file per process; busy timeout is set
  before WAL checks. Health is computed once per request/render.
- **Layout:** job detail page shows status action card before tabs, facts collapsed at bottom,
  ready edit form collapsed; System page Timing summary last.
- **Tests:** 1240 passing.

## 3.3.0 — input-first processing and task pages (2026-12-16)
- Upload creates `draft` jobs with trunk/date/cycle/files collected; worker ignores drafts.
- Saving fields/mapping only stores inputs; explicit `/jobs/{id}/process` transitions to `received`.
- `processed_inputs_hash` detects stale inputs; approval/reprocess gates; daemon skips stale diffs.
- Dedicated Inputs, Review, Schedule and Rollback pages; blocked Review hides the approve form;
  Job shell shows Next task links only; queue deep-links to task pages.
- **Tests:** 1249 passing.

## 3.3.1 — review follow-ups (2026-12-16)
- Draft jobs protected by local archive/deck retention.
- Dashboard uploads accept `.zip`; multi-candidate ZIPs stop as `needs_input`.
- Task tabs reload via `HX-Trigger: taskContentChanged` only when idle; Schedule page has Refresh
  status link and schedule POST redirects back there.
- Draft discard endpoint with CSRF/confirmation and shared-file protection.
- **Tests:** 1255 passing.

## 3.4.0 — portal contract probe and route split (2026-12-16)
- `--check-portal` read-only probe (`portal_contract.py`, optional `--check-portal-export`).
- `webapp/routes/jobs.py` split into `job_context.py`, `job_pages.py`, `job_actions.py`; `jobs.py`
  now composes the page and action routers.
- **Tests:** 1262 passing.

## 3.5.0 — ZIP extraction and merge (2026-12-16)
- Upload expands CSV/XLSX files from all nested ZIP folders across multiple archives; source files
  appear on the Inputs page.
- Merge checkbox on Upload/Inputs controls one merged converted deck vs one per file; migration
  005 adds `jobs.merge_files`, included in `inputs_hash`.
- **Tests:** 1265 passing.

## 3.6.0 — security and data-safety hardening (2026-12-18)
- Login throttle trusts `X-Real-IP` / the right-most `X-Forwarded-For` entry; dashboard refuses a
  blank `WEB_SECRET_KEY` instead of a known development fallback.
- Partial-resume publish guard moves a mismatched non-empty deck to `needs_input` without
  uploading; `--worker` holds the single-instance `data/worker.lock`.
- Export-to-pagination fallback is recorded in timing telemetry; failed upload-job creation removes
  unreferenced archive files.
- **Tests:** 1304 passing.

## 3.7.0 — dashboard UI refresh and global learning (2026-12-18)
- Topbar logout account button; Queue → Dashboard (`/dashboard`), Upload → Upload a Deck, Jobs →
  Rate Activation Tasks; breadcrumb `Dashboard › Task #N › Inputs › Mapping › Review › Schedule`
  with always-visible dedicated step pages and secondary Preview/Diff/Files/History tabs.
- Upload billing-cycle default/trunk-active-deck hint and filename date `filename_hint` provenance
  (mismatch with file date stops processing); local-only delete for safe task states + per-file
  remove on Inputs; migration 006 global column aliases shared across all trunks/carriers with
  transforms still carrier-scoped.
- **Tests:** 1332 passing.

## 3.8.0 — security/web logging and audit hardening (2026-12-18)
- Structured web/security JSONL `logs/web.jsonl`: login success/failure/throttle/logout, CSRF
  rejections, mutation requests and 4xx/5xx responses with `request_id`, actor, trusted client IP,
  path, status and latency; unhandled 500s log a redacted traceback matching `X-Request-ID`.
- Append-only `data/admin_audit.jsonl`: task deletions, source-file removals and learning profile/
  alias mutations; JSONL files are forced owner-only (`0600`); logrotate example points at
  `/root/Dumm-E`.
- **Tests:** 1347 passing.

## 3.9.0 — immediate activation, safe rollback deletion, horizontal breadcrumb (2026-12-18)
- Task breadcrumb locked to one horizontal scrollable row with versioned CSS/JS URLs.
- Review gains **Approve & publish + activate immediately**; uploaded rows for that path have the
  `effective_date` header with blank values while the deck name uses the job's effective date.
  Immediate approval is blocked while another activation is pending/running on the trunk.
- Rollback deletes the rolled-back deck only when Dumm-E created it and no trunk (outbound or
  inbound) references it; otherwise rollback succeeds and records a kept-deck warning everywhere.
- Migration 007 adds `jobs.activate_now`.
- **Tests:** 1358 passing.

## 3.10.0 — discard uploaded/scheduled tasks (2026-12-18)
- Uploaded and scheduled tasks get a **Discard task** action on the header, Inputs and Schedule
  pages with confirmation; schedules cancel pending activation and queue a `discard_task` worker
  command. Pending state is shown while the worker runs.
- Worker deletes the unactivated switch deck only when Dumm-E created it and no trunk references
  it (same safety helper as rollback), then removes local rows/files; delete failures keep the
  task with `discard_failed` event/notification for retry.
- **Tests:** 1362 passing.

## 3.11.0 — ops reliability, audit visibility, workflow safety (2026-12-18)
- `deploy.sh` restart/health check; service/nginx templates use `/root/Dumm-E`, `UMask=0077`,
  worker unit and HSTS.
- `/audit?view=admin` filters/paginates admin audit with CSV export; `/system` shows recent
  security events; error page links Dashboard; admin audit rotates.
- Filename-only dates add a `filename_date_unconfirmed` warning requiring acknowledgement;
  discard-pending tasks poll and redirect to dashboard with a discarded notice on completion.
- **Tests:** 1370 passing.

## 3.12.0 — discard failure UX, ownership ledger, audit/backup durability (2026-12-18)
- Failed discards refresh the task page and show a retryable error message; pending discard polling
  handles failure and deletion.
- Migration 008 adds the `owned_decks` SQLite ledger; publish/rollback/discard use it with
  operations-log fallback/backfill.
- `/audit?view=security` filters/exports web security history (including rotated `.1`) and
  `/system` links to Audit/Admin/Security views; admin audit reads rotated history.
- `--verify-latest-backup` plus `backup_failed` notifications; backup service runs backfill/verify
  with production paths and `UMask=0077`.
- **Tests:** 1380 passing.

## 3.13.0 — self-test, retention/ownership and backup durability (2026-12-18)
- `--self-test` scratch-deck create/upload/activate/restore/delete cycle restricted to
  `BTCL TNT TRUNK`, with safe cleanup reporting.
- `deck_retention` merges the `owned_decks` ledger and forgets deleted decks; `--backup-db` also
  archives JSONL audit/operations logs (including rotated segments) and log rotation keeps
  multiple numbered segments (`WEB_LOG_ROTATIONS`/`ADMIN_AUDIT_ROTATIONS`).
- **Tests:** 1391 passing.
