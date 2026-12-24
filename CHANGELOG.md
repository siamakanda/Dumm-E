# Release history

### 3.15.0 — 2026-12-23

- **Workflow revision:** uploads auto-start processing once (no repeated replay on inputs save),
  duplicate confirmation reuses staged files, billing-cycle confirmation at upload, combined
  Review with inline details and approval-time schedule choice, publisher auto-scheduling,
  stage-aware Retry publish / Reschedule activation, four-step task breadcrumb, current-step
  routing and split Schedule views (Upcoming / Awaiting schedule / History).
- **Portal API contract health:** read-only canary + live-operation classifications, broken/urgent/
  recovered alerts through email, operation TTL, degraded/re-breaking alerts and preservation of
  live failures across passing probes.
- **Notifications & email:** durable outbox with pruner and background dispatcher; human-readable
  plain-text email bodies; activation notifications; dashboard-managed recipients, sender/subject
  overrides, event-group preferences, delivery history and retry-failed actions; SMTP credentials
  stay in `.env`; web routes enqueue without blocking on SMTP.
- **Dashboard/UI:** Slate & Teal palette, trimmed dashboard and Settings layout with section nav,
  consistent breadcrumb/table/card alignments, archive/unarchive for active and rolled-back tasks,
  login-session invalidation on password change, unknown-path 404s and `/health` alias.
  Settings is split into dedicated routed pages under `/settings`: Overview, Users, Notifications,
  Diagnostics and My account, with Mappings (`/learning`) and Audit (`/audit`) in the same nav.
  User management moved from inline Settings cards to list, add and per-user pages; `/system`
  redirects to `/settings`. The top bar shows a live server-synchronised UTC date/time clock, the
  account block has an explicit **Sign out** button instead of making the identity itself a logout
  control, and the Upload a Deck picker accumulates additional files across selections and drops.
  Task pages are a two-step workspace: **Review Deck → Activate**. Inputs are edited on an
  optional **Edit** utility page and shown read-only on Review Deck; reference views
  (Rate Chart, Preview, conditional Mapping, Files, History) are nested under Review Deck, status
  is one banner, and activation choice moved out of Review into Activate. Publishing progress,
  verification and Retry publish are folded into Activate, so there is no separate Publish page;
  `/jobs/{id}/publish` redirects to `/activate`. The separate Full diff page was removed (the
  Review diff table handles filters/pagination and CSV download); `/jobs/{id}/diff` redirects to
  Review. Old `/understood` and `/schedule` task URLs remain as aliases.
- **Rate Chart:** Review Deck tab shows the uploaded deck's rate distribution as an HTML/CSS
  histogram by price band, with a metric selector for Inter / Intra / Indeterminate, selectable
  band width (Auto or fixed steps) and prefix counts/percentages, lowest/highest/median summary,
  and an accessible table fallback. Auto mode sizes bands for the dense range through p95 and
  groups the tail into one explicit overflow bar, so a few high rates do not flatten the chart
  into one bucket. When the diff has per-prefix rows and an active deck, the tab becomes a
  paired horizontal bar comparison titled with the uploaded and active deck names: shared bands
  and count scale, Uploaded Deck and Active Deck bars per band with exact counts/shares, an
  Uploaded - Active delta badge, compact summary, and an accessible table. Fallbacks show the
  uploaded deck only with a note when no active deck exists, the diff is pending/failed, or diff
  detail aged out. Rates are streamed from the converted CSV (or diff rows) with Decimal parsing;
  no chart library or pandas load is added.
- **Preview polish:** summary cards, compact finding summaries with affected-row counts,
  first-row samples, jump-to-row links and Review deep links (full affected-row tables stay in
  Review Deck), formatted counts, downloadable converted CSV, 1-based row numbering, sticky
  converted-rows table with default 30 rows per page (30/50/100 selector, server cap 100),
  First/Last and go-to-page navigation with `#preview-rows` anchors, filter-aware empty states,
  preserved page size on finding jumps, and accessible highlighted target rows.
- **Activate polish:** title-case state cards and actions, full-width layout when no discard
  sidebar is present, deck names in pending-schedule warnings/live/discard cards, clearer
  immediate-vs-scheduled activation copy, grouped current-schedule panel with relative time and
  cancel-schedule confirmation.
- **Settings polish:** overview At A Glance status tiles, truthful portal/sync status with
  failed/pending details, CPU/uptime tiles and usage thresholds, visible diagnostics summary
  with formatted sizes and status pills, a direct My Account password form, split Notification
  cards for status/recipients/options/outbox, and Title Case settings headings and actions.
- **Rollback polish:** full-width Roll Back card with deck names for current/restored decks,
  scannable impact bullets, inline validation errors, pending rollback state without duplicate
  form, friendly unavailable state, richer recent activity and task summary side panels.
- **Intelligent billing cycle suggestions:** trunk sync now prefers the confirmed active-deck
  job cycle for Dumm-E-created decks, then recent confirmed trunk-job history before the portal
  deck field, records the source (`job`, `job_history`, `portal`, carried/default), refreshes
  active deck and cycle after activation/rollback, repairs legacy 6/6 values on worker startup,
  and the upload form shows a source badge plus dynamic First X/T-second helper text
  (migration `015_trunk_billing_cycle_source.sql`).
- **Review diff race fix:** a ready job whose diff has not recorded progress yet now shows
  "Rate comparison is still computing" instead of a false unavailable blocker, polling carries an
  explicit pending marker so completion refreshes the page, Open Diff appears only for genuinely
  unavailable diffs, and findings summarize affected row counts with first examples instead of
  dumping raw row JSON.
- **Review comparison polish:** prefix normalization adds USA country code `1` when missing;
  Review, Preview and affected-row tables split prefixes into Country Code / NPA / NXX;
  Validation Findings cards show first 30 affected rows with an expandable full table and deck
  coverage metrics; Rate Comparison uses Current/New terminology, drops noisy `Terms changed`
  in favor of **No Rate Change**, shows signed **% Change**, and supports NPA, NXX and full
  prefix search in Review and Preview (backend keys `npa`/`nxx` on diff rows); prefix columns
  are visually compact and grouped so `Country Code NPA NXX` reads like one full prefix.
- **Review Deck polish:** zero-change comparisons show a "No per-prefix rate changes" callout and
  collapse all unchanged rows behind a disclosure; the Comparison Result filter adds
  **Changes Only**, paging adds First/Last and go-to-page with `#review-diff` anchors, counts are
  formatted throughout, Current/New rates align to matching precision, approval warnings show
  friendly titles, affected-row counts and finding links, and single-file source wording no longer
  mentions "separate converted files".
- **Pending discard / rollback polling fix:** uploaded tasks with a pending discard command and
  active tasks with a pending rollback now render the Progress Status polling card, show dedicated
  Discarding task / Rolling back deck hero states, and automatically redirect or refresh when the
  worker finishes. Activation controls are hidden while a discard is pending, and duplicate
  inline discard notices were removed.
- **Discard confirmation clarity:** the confirmation page now states the concrete deck outcome
  (Dumm-E-owned decks may be removed; non-owned decks stay on the switch), uses state-aware
  headings/leads, shows local time and a countdown for the current schedule, reassures that the
  live deck is unchanged, links the checkbox to consequences, and progressively disables the
  danger button until confirmation while keeping safer mobile button order.
- **Discard / delete confirmation redesign:** the confirmation page is now a focused danger-zone
  card with friendly status badge, resolved trunk name, deck name and ID, formatted row count,
  current pending schedule, scannable consequence bullets, required acknowledgement checkbox
  explaining exactly what is deleted, and Back to Task plus solid danger confirm actions. The
  ambiguous Files count is gone; pending and blocked states use the same card layout.
- **Upload utility and discard confirmation polish:** missing discard confirmation now re-renders
  the delete/discard confirmation page with the error instead of the Upload utility. The Upload
  utility is single-column and full width, drops "Step 1" workflow labeling, hides merge wording
  for single-file tasks, links back to Activate for post-review states, shows discard pending or
  failed notices inline and places Discard Task in a bottom action row. The status card now shows
  local time inline after the UTC run time instead of a separate dash placeholder.
- **Scheduled Activation danger footer:** Discard Task moved below the Edit Schedule disclosure into
  a separated danger footer with explanatory copy, keeping Cancel Schedule beside the current
  schedule and Save Schedule inside the editor.
- **Schedule editing and status card:** Scheduled Activation now shows the current schedule with
  **Cancel Schedule** and **Discard Task** actions plus an **Edit Schedule** disclosure that
  reveals the date/time editor on demand (errors and activation failures open it inline), and
  saves with **Save Schedule**. The Progress Status card is now a compact status hero with icon,
  state pill, auto-update indicator, scheduled run time/local time/countdown facts and styled
  progress bars for publishing, conversion and comparison states, including partial polling.
- **Scheduled activation polish:** a job's own pending schedule no longer appears as
  "Another Schedule Is Pending" or requires the replace checkbox; rescheduling the same job
  replaces its own pending assignment while another job's schedule still requires confirmation.
  Change Schedule now reports "Activation rescheduled", labels distinguish new date/time, rows
  are comma-formatted, and helper copy separates Cancel Schedule from Discard Task.
- **Activate discard placement:** removed the separate Discard Task sidebar card from Activate.
  Discard Task now sits at the bottom action row of the Ready To Activate and Scheduled
  Activation cards as a danger-styled link to the existing delete confirmation page, while
  pending and failed discard states render as inline notices above the activation controls.
- **Review approval placement and logic:** the Approve deck card now sits full-width at the bottom
  of Review Deck instead of a sticky sidebar, with a two-column desktop interior (warnings and
  low-coverage acknowledgement beside billing confirmation, summary and actions). Removed the
  unimplemented Delta deck-type choice so approvals always record a full replacement; warning and
  low-coverage checkboxes are required; low-coverage copy explains that prefixes absent from the
  deck will not be included; billing/LRN wording is factual and deduplicated; and the action is
  labeled **Approve & Start Publishing** with accurate asynchronous-publishing copy.
- **Rate Chart combined distribution + cumulative chart:** one SVG chart fuses grouped per-band
  bars with **New Deck** / **Current Deck** cumulative coverage on the same prefix-count scale;
  New Deck uses a solid green cumulative line and Current Deck a dashed gold line with hollow
  ring markers so overlapping curves stay visible. Native tooltips expose Band and Cumulative
  values, Below/Up To/All Rates boundaries, and the accessible table carries cumulative columns.
- **One-command deployment:** `deploy.sh --pull` now ignores untracked files, pulls as the repo
  owner, backs up SQLite, installs dependencies only when lock files changed, applies migrations
  as the service user, restarts and health-checks, rolls back code on failure, and adds a
  read-only `--status` production report.
- **Multi-user accounts:** SQLite `users` table (migration `014_users.sql`), legacy `.env` admin
  seeded only while the table is empty, Settings → Dashboard users card (add/edit username,
  display name and role, enable/disable, reset password, delete with confirmation), roles
  `admin` / `operator`, per-user session epochs, last-active-admin protection, and audited user
  changes.
- **Ops:** hardened systemd web/worker/backup units under `/opt/dumm-e` with `Restart=always`,
  unit installer + `--pull`/`--test`/rollback in `deploy.sh`, staged-upload cleanup on worker
  startup. Linux + systemd is the only supported runtime; Windows Task Scheduler/tray code and
  launchers were removed. Finished-task per-prefix diff rows age out after 3 days while summaries
  remain, finished-task archive files age out after 14 days (task metadata stays), archived tasks
  can be cleaned after 30 days with `--cleanup-archived-tasks`, the default local backup count is 3,
  runtime and development dependencies are split, and README release history/API notes moved to
  `CHANGELOG.md` and `docs/portal-api.md`. Added `requirements.lock` for the production Python 3.14
  closure, Dependabot for pip/GitHub Actions, gzip/static caching and HTTP/2 in the nginx vhost,
  and an optional external `HEALTHCHECK_PING_URL` heartbeat from the worker.

### 3.14.1 — 2026-12-21

#### Refreshed screenshots and final button-style polish

- **Screenshots:** recaptured all live operator screenshots (Dashboard, Review task, Schedule,
  Upload, Learning, Settings, mobile Dashboard/Review, dark-mode Settings) from the 3.14.x UI and
  updated their README captions/note.
- **Button contrast fix:** secondary submit controls (Settings Sync/Disable/Enable, Schedule
  Cancel, task actions) now keep their intended white/text/danger styling instead of inheriting
  the primary teal submit style; bumping to 3.14.1 also cache-busts the stylesheet URL.
- **Live browser QA:** verified no horizontal overflow at 390px on Dashboard, Upload, Schedule,
  Settings and Review; verified the change-schedule dialog, immediate-activation confirmation
  panel and absence of console errors. Cleaned up the temporary local BTCL TNT review task used
  for the capture; no switch decks were changed.
- **Tests:** 1398 tests passing; `ruff check .` clean.

### 3.14.0 — 2026-12-21

#### Operator UI redesign, combined docs and worker-status fixes

- **Operator UI redesign from `design/` mockups:** new quiet sidebar workspace shell (Dashboard,
  Upload a Deck, Schedule, Settings), shared design tokens, status chips, cards, dialogs and
  responsive breakpoints for desktop/tablet/mobile.
- **Dashboard:** live summary cards (needs attention, ready for review, scheduled/active), compact
  search/status/trunk/sort toolbar, task table with deck names/actions, distinct empty and
  filtered-empty states, and amber worker-offline/stale banner with last-seen time.
- **Review and task workspace:** task header and horizontal step bar; validation findings with
  coverage; embedded compact rate diff (metrics, search/filter, table, pagination); redesigned
  Approve deck sidebar with warnings, deck-type choices, publish summary, two-step immediate
  activation confirmation and reject flow; redesigned Inputs, Mapping, task Schedule and
  Rollback/Delete pages; active deck card with live/previous deck comparison.
- **New `/schedule` screen:** Upcoming / History tabs, search/trunk/sort filters, formatted UTC
  activation/event times, contextual actions (Change time, Cancel, Set activation, Roll Back,
  Retry, View restore), and a change-scheduled-activation dialog at
  `/schedule?change_job=ID` with pending-activation replacement confirmation.
- **Settings screen at `/system`:** Portal & Trunks with sync action, Remembered Mappings with
  enable/disable and review-needed badges, System & Diagnostics tiles (worker heartbeat, recent
  activity, backup status) and collapsible advanced diagnostics preserving the detailed
  worker/runtime/event/command/security/timing views.
- **Upload and Login:** redesigned Upload a Deck carrier-files/deck-details layout with file
  preview, client-side file type/size list, duplicate/error callouts and advanced merge option;
  branded centered sign-in card.
- **Worker status and deploy:** `systemd_timer.task_status()` now falls back to a loaded system-wide
  `dumm-e-worker.service` (production hardened units), so `--status` reports the running worker and
  `./deploy.sh` exits 0; deploy restart supports system units. Backup artifacts are created
  owner-only (`0700` directory / `0600` files).
- **Documentation:** merged all previous markdown docs into one combined `README.md`; added the
  `design/` mockups and documented the redesigned routes/states.
- **Tests:** 1398 tests passing; `ruff check .` clean.

### 3.13.0 — 2026-12-18

#### Self-test, retention ledger integration and durable backups

- **`--self-test` (`self_test.py`):** end-to-end scratch deck round trip restricted to exactly one
  `BTCL TNT TRUNK` trunk: creates a uniquely named scratch deck, uploads/verifies two template
  rows, activates and reads the trunk back, restores the previous deck with verification, and
  deletes the scratch deck. Failure cleanup restores the trunk and deletes the deck where safe,
  reporting any kept deck/cleanup issue; cli dispatch is non-interactive.
- **Deck retention uses the ownership ledger:** `deck_retention.load_created_decks` merges
  `owned_decks` (plus job trunk hints); successful `apply_deck_prune` deletion calls
  `deck_ownership.forget`.
- **Backup durability:** `backup.backup_audit_files` archives existing JSONL audit/operations logs
  (including rotated segments) into `dumm_e-audit-*.tar.gz` with owner-only mode and rotation;
  `--backup-db` writes it beside the DB snapshot and reports it.
- **Log retention:** `WEB_LOG_ROTATIONS` and `ADMIN_AUDIT_ROTATIONS` (default 3) keep multiple
  numbered rotated segments; `records()`/`tail()` and the audit pages read all segments.
- **Tests (+11: 1380 → 1391):** self-test happy/refusal/cleanup/CLI cases, retention ownership
  integration, audit-file backup archive/rotation/CLI, multi-segment admin audit rotation.

### 3.12.0 — 2026-12-18

#### Discard failure UX, durable deck ownership, audit/backup durability

- **Discard failure visibility:** failed `discard_task` commands now show “Discard failed: …” on
  the Inputs/Schedule task pages with the Discard action retryable; pending discard polling sends
  `HX-Refresh` when the command ends without deleting the task, and the job's latest
  discard event drives the message.
- **DB-backed deck ownership (migration `008_deck_ownership.sql`):** `owned_decks` ledger records
  decks created by CLI/dashboard publish (and recovered/resumed decks); rollback/discard check the
  DB first, fall back to `operations.owns_deck` and backfill old records (including worker startup
  backfill from `operations.jsonl`); deleted decks are forgotten.
- **Audit durability/visibility:** `admin_audit.records()` includes the rotated `.1` segment (so
  `/audit?view=admin` and CSV retain history); new `/audit?view=security` view filters/exports
  `web_log` events (including rotated history, `/audit/security.csv`); `/system` links to Audit,
  Admin audit and Security events.
- **Backup verification/notifications:** new `--verify-latest-backup` verifies the newest snapshot;
  backup/verify failures notify via `notify.send("backup_failed", ...)`; backup service template
  uses `/root/Dumm-E`, `UMask=0077`, logs to `logs/backup.log`, and runs
  `--backup-db` followed by `--verify-latest-backup`. README paths updated to `/root/Dumm-E`.
- **Tests (+10: 1370 → 1380):** deck-ownership ledger/backfill, discard-failure refresh/UI,
  security audit view/filter/CSV, backup latest/verify/notify, rotated admin audit, deploy backup
  template.

### 3.11.0 — 2026-12-18

#### Operations, audit visibility and workflow safety

- **Deploy reliability:** new `deploy.sh` restarts `dumm-e-web` + `dumm-e-worker`, waits for
  `/healthz` and runs `dumm_e.py --status`; deploy templates now point at `/root/Dumm-E`, include
  `UMask=0077` and a worker unit, and the nginx template sets HSTS.
- **Audit/security visibility:** `/audit?view=admin` shows filtered, paginated append-only admin
  audit records with CSV export (`/audit/admin.csv`); `/system` shows the latest 20 web/security
  events; `admin_audit.jsonl` rotates at `ADMIN_AUDIT_MAX_BYTES` (default 5 MB); error pages link
  back to Dashboard.
- **Filename-date safety:** a `filename_hint` effective date used because the file has no date
  column now adds a `filename_date_unconfirmed` warning requiring Review acknowledgement (or an
  Inputs correction/reprocess).
- **Discard polling:** while a `discard_task` is pending, uploaded/scheduled task pages poll and
  redirect to the dashboard with a "Task discarded." notice once the worker removes the task.
- **Tests (+8: 1362 → 1370):** admin audit rotation/view/filter/export, system security tail,
  filename-hint warning cases, discard polling/redirect, and deploy asset checks.

### 3.10.0 — 2026-12-18

#### Discard uploaded/scheduled deck tasks

- **Discard task action** for `uploaded` and `scheduled` tasks on the task header, Inputs page and
  Schedule page (with deduplicated confirmation page `/jobs/{id}/delete`; scheduled tasks cancel
  their pending activation schedule first). The action queues a worker `discard_task` command and
  shows a pending note/notice until the worker finishes.
- **Worker safe deck cleanup:** reuses the rollback deck-ownership/reference checks, deleting the
  unactivated switch deck only when Dumm-E created it and no outbound/inbound trunk references it;
  if the switch delete fails the task is kept, a `discard_failed` event is recorded and
  `task_discard_failed` is notified so Discard can be retried. Skipped-deck discards proceed with a
  warning (`task_discard_warning`).
- **Cleanup/audit:** shared `jobs.delete_job_rows` + `uploads.cleanup_archived_files`; admin audit
  records `task_discard_requested` and `task_discarded`.
- **Tests (+4: 1358 → 1362):** uploaded/scheduled discard UI/confirmation/queueing, pending state,
  worker deck deletion + local cleanup, and switch-delete failure rollback.

### 3.9.0 — 2026-12-18

#### Task workflow and activation options

- **Breadcrumb stays horizontal:** task breadcrumb is now locked to a single horizontal row
  (`flex-direction: row`, `flex-wrap: nowrap`, horizontal scroll on narrow screens); CSS/JS links
  carry `?v=<app version>` so a stale cached `app.css` cannot make the trail render vertically.
- **Approve & publish + activate immediately:** second button on the Review approval form. The
  worker creates/uploads/verifies the deck and immediately schedules, activates and read-back
  confirms it on the trunk (same rollback snapshot/assignment audit). For this path every uploaded
  rate row keeps the `effective_date` column header but its value is blank; the job's effective
  date is still kept for the deck name. Immediate approval is blocked if another activation is
  pending/running on the trunk; a race falls back to uploaded with a recorded event/notification.
- **Rollback deletes the rolled-back deck safely:** after restoring and read-back confirming the
  previous deck, the worker deletes the rolled-back deck only when Dumm-E created it (per
  `operations.jsonl`) and no trunk (outbound `rate_deck_id` or inbound `inbound_rate_deck_id`) still
  references it. If still referenced or deletion fails, rollback still succeeds and records a
  warning (`deck_deleted` / `deck_delete_skipped` / `deck_delete_error`) in the audit, job event,
  notification, CLI output and rolled-back task page.
- **Migration `007_immediate_activation.sql`:** adds `jobs.activate_now`.
- **Tests (+11: 1347 → 1358):** immediate activation flow/blanking/pending block, rollback deck
  deletion safety cases, operations ownership helper, breadcrumb cache-busting/CSS assertions.

### 3.8.0 — 2026-12-18

#### Security/web logging and audit hardening

- **Structured web log (`logs/web.jsonl`, `web_log.py`):** rotating JSONL for login success/
  failure/throttle/logout events, CSRF rejections, mutation requests (POST/PUT/PATCH/DELETE) and
  every 4xx/5xx response, carrying `request_id`, actor, trusted client IP, method/path, status and
  latency. Unhandled server errors log a redacted, bounded traceback; error pages and responses
  carry the matching `X-Request-ID`.
- **Append-only admin audit (`data/admin_audit.jsonl`, `admin_audit.py`):** records task deletions
  (before `job_events` is removed), source-file removal, mapping remembers and learning profile/
  alias create/toggle/keep mutations.
- **File permissions / rotation:** `config.append_jsonl` forces JSONL log/audit files to `0600`;
  the example logrotate template now points at `/root/Dumm-E`; `.env.example` documents `WEB_LOG`,
  `WEB_LOG_MAX_BYTES` and `ADMIN_AUDIT`.
- **Tests (+15: 1332 → 1347):** `test_web_log.py`, `test_admin_audit.py`, `test_web_hardening.py`
  (auth/CSRF/500/mutation request-id correlation, redaction, owner-only permissions, admin audit
  deletion/learning events).

### 3.7.0 — 2026-12-18

#### Dashboard UI and task workflow

- **Topbar/nav refresh:** the logout control is a styled account button matching the theme;
  Queue → **Dashboard** (canonical `/dashboard`, `/queue` still resolves), Upload → **Upload a
  Deck**, Jobs → **Rate Activation Tasks** in the dashboard table and task headings.
- **Breadcrumb + dedicated pages:** task pages share
  **Dashboard › Task #N › Inputs › Mapping › Review › Schedule**, with every workflow step always
  visible and its own page (locked explanation when not applicable); the 10-step progress pills
  were removed and Preview/Diff/Files/History became secondary reference tabs.
- **Upload prefills:** billing cycle defaults to `12/6` and follows the chosen trunk's active-deck
  `billing_cycle` (stored locally by `directory.sync_trunks`); a filename date is prefilled as a
  `filename_hint` and a different/unparseable date inside the file stops processing as
  `needs_input` until the operator confirms it on Inputs.
- **Delete/discard:** local-only deletion for safe states (`draft`, `needs_input`,
  `ready_for_review`, `failed`, `rolled_back`) via a dashboard action, a `/jobs/{id}/delete`
  confirmation page and the Inputs card; `received`/`approved`/`uploaded`/`scheduled`/`active` and
  tasks with active work are blocked. Switch decks are never deleted from this action. Source files
  can be removed individually from editable tasks on Inputs.

#### Global learning engine

- **Migration `006_global_learning.sql`:** adds `global_column_alias` (backfilled from active
  carrier profiles) and `jobs.effective_date_source`.
- **Global column aliases:** remembered column names are searched across all trunks/carriers, with
  fallback job mapping → carrier profile → global profile/aliases → built-in aliases. Rate-scale
  and currency transformations remain carrier-scoped in `header_profile` and are never reused
  globally. Remember works for carrier-less trunks too; the Learning page manages global aliases.

#### Tests (+28: 1304 → 1332)

- New `test_directory.py`; filename-date, provenance/mismatch, upload prefill, delete/remove-file,
  breadcrumb/nav and global learning tests across the existing suites.

### 3.6.0 — 2026-12-18

#### Security and live-data safety

- **Login throttle identity:** `_client_ip` now trusts nginx's `X-Real-IP` and the right-most
  `X-Forwarded-For` entry (never the client-supplied left-most entry), so rotating the forwarded
  header can no longer reset the throttle bucket.
- **Fail-closed dashboard secret:** `create_app()` raises when `WEB_SECRET_KEY` is blank instead of
  falling back to a known development key that could forge an admin session cookie.
- **Partial-resume guard:** when a dashboard publish resumes an existing deck, a non-empty deck
  whose row count differs from the converted rows (or cannot be read) moves to `needs_input`
  instead of re-uploading into it and duplicating prefixes.
- **Single-instance worker:** new `worker_lock.py` holds `data/worker.lock` (OS-released advisory
  lock) so a second `--worker` exits 2 instead of racing the first over commands/assignments.

#### Robustness, tooling and docs

- `portal.get_deck_rows` records an `export_deck_rows_fallback` timing event with the reason when
  the async export path falls back to paced pagination.
- Failed upload-job creation removes archive files that no `job_files` row references.
- `requirements.txt` pins the tested versions (numpy per Python version); CI adds Python 3.14;
  ruff now checks the full Pyflakes `F` set and unused imports/variables were cleaned up.
- Docs: the product specification records the dashboard/continuous-worker owner decision and the
  portal base-URL rule; `install.sh` wording fixed; the status "what's next" list was trimmed to open
  items.

#### Tests (+39: 1265 → 1304)

- New `test_worker_lock.py`, `test_csvsafe.py`, `test_approvals.py`, `test_panel.py`,
  `test_scheduling.py`; security/resume/fallback/cleanup regressions added to
  `test_web_security`, `test_web_shell`, `test_job_publisher`, `test_daemon`, `test_portal`,
  `test_uploads`, `test_web_d1`.

### 3.5.0 — 2026-12-16

#### ZIP extraction and dashboard merge

- **Recursive ZIP extraction:** upload expands every CSV/XLSX member from all nested folders in
  each ZIP (including multiple ZIPs in one upload), skips hidden/`__MACOSX`/non-deck files, guards
  size/empty-file/traversal cases, and lists each extracted file on the Inputs page.
- **Merge choice:** new upload checkbox and Inputs checkbox `merge_files`; true merges all source
  frames into one converted deck in `job_runner` (one converted file, one validation pass), false
  keeps one converted file per source. Migration `005_merge_files.sql` adds `jobs.merge_files`;
  merge flag changes trigger `reprocess_needed` via the inputs hash.
- **Tests (+3: 1262 → 1265):** nested multi-ZIP extraction, separate-vs-merge conversion, empty-ZIP
  rejection, merge inputs-hash behavior; migration version updated to 5.

#### Maintenance

- Version 3.5.0; docs updated.

### 3.4.0 — 2026-12-16

#### Portal contract probe and route split

- **Read-only portal probe:** new `--check-portal` (optionally `--trunk NAME` and
  `--check-portal-export`) checks login/list/deck metadata/row count and optionally deck rows via
  the normal read path, reporting failures without writes. Implemented in `portal_contract.py` with
  unit tests.
- **Route split:** `webapp/routes/jobs.py` is now a router facade including `job_context.py`
  (shared helpers/context/constants), `job_pages.py` (GET pages/partials/downloads), and
  `job_actions.py` (state-changing POST routes).

#### Tests

1262 tests passing; `ruff check .` clean.

### 3.3.1 — 2026-12-16

#### Review follow-ups

- **Draft retention fix:** local archive cleanup now protects `draft` jobs (and deck retention
  treats draft as non-terminal), so unsent draft files cannot be pruned.
- **ZIP dashboard uploads:** `.zip` is now accepted on the Upload page; single CSV/XLSX ZIPs convert,
  multi-candidate ZIPs stop as `needs_input` without guessing.
- **Task refresh:** status changes/diff completion on task tabs now send
  `HX-Trigger: {"taskContentChanged": true}`; the client reloads only when idle (`canPoll`).
  Schedule page has a Refresh status link and successful schedule POST redirects back to it.
- **Draft discard:** `POST /jobs/{id}/discard` (CSRF + confirmation checkbox) deletes a draft job
  and its unreferenced archived files safely, preserving files shared with another job.
- **Docs sync:** updated stale implementation notes and README workflow details.

#### Tests

1255 tests passing; `ruff check .` clean.

### 3.3.0 — 2026-12-16

#### Input-first processing gate and dedicated task pages

- **Collect inputs first:** Upload now captures trunk, effective date, billing cycle and files up
  front and creates a `draft` job. The worker never processes drafts. Understood/Mapping saves store
  inputs only; they no longer re-queue conversion or clear diffs.
- **Explicit processing:** new `POST /jobs/{id}/process` and **Start processing** / **Reprocess
  deck** actions. Migration 004 adds `processed_inputs_hash`; after conversion the worker stores
  the input hash. Editing ready-job inputs sets `reprocess_needed`, blocks approval in the UI and
  backend, and requires explicit Reprocess. `daemon.py` skips auto-diff for stale inputs.
- **Dedicated task pages:** removed approve/schedule/rollback forms from the shared job shell. New
  **Inputs**, **Review & approve** (`/jobs/{id}/review`), **Schedule** (`/jobs/{id}/schedule`) and
  **Rollback** (`/jobs/{id}/rollback`) pages. When approval is blocked, Review shows only
  blockers and fix links and hides the approval form/warnings/deck controls entirely.
- **Queue links** now go straight to the relevant task page.
- **Worker single-run:** saving inputs never starts worker work; conversion and diff run once after
  Start/Reprocess.

#### Tests

1249 tests passing; `ruff check .` clean.

### 3.2.0 — 2026-12-16

#### Dashboard responsiveness, typing protection and page order

- **Stop endless polling:** job status polling now runs only while work is active (received,
  publishing, diff pending, rollback pending). Stable jobs render no poll attributes. Removed the
  forever-polling `page_status` branch and all full-page `HX-Refresh` responses.
- **No typing loss:** status changes/diff completion now return out-of-band swaps for
  `#job-actions` and `#job-status-badge`, leaving focused fields, drafts and radio/checkbox choices
  untouched. Background polls pause while typing, while a form has unsaved edits, or when the tab
  is hidden (`canPoll()`); mapping/schedule typing previews are marked quiet so they don't flash
  the top progress bar.
- **DB write contention fixed:** `db.connect`/`assignments.connect` set `busy_timeout` before WAL,
  skip redundant WAL changes, and run migration/schema setup once per DB file per process (cache +
  lock). Web views do one health query per render instead of two, and status polling uses a minimal
  query context.
- **Buttons fixed:** moved Retry out of the polled status card into the status action card, update
  action panels only via OOB swaps, and only one primary action card is rendered per status.
- **Page order:** job page order is header/alerts → progress → status action card → tabs/content
  → collapsible job details. Ready-for-review edit fields are collapsed under “Edit fields
  (optional — saving does not approve)” with a **Save fields** button. System page puts Timing
  summary last.

#### Tests

1240 tests passing; `ruff check .` clean.

### 3.1.3 — 2026-12-16

#### UI loading/background feedback

- **Top request progress bar:** a fixed 3px top bar and screen-reader live region appear during
  form submissions and user-initiated HTMX requests, then finish/fade; background polls
  (`data-bg-poll`) are skipped so the bar does not flash continuously. Respects reduced motion.
- **Live worker-activity pill:** `health.background_activity()` summarizes active conversion/diff
  progress settings, queued/running commands, received jobs and approved jobs; the header pill
  polls `GET /partial/activity` every 3s and shows labels like
  `Converting job #12 (1/2) · Computing diff for job #13 (400 rows) · Command sync_trunks (running)`,
  `Worker idle`, or `Worker down` (with a spinner dot while busy).
- **Visual job progress:** job status panels now include native `<progress>` bars (determinate
  for conversion file progress, indeterminate for diffs) with explicit “updates automatically;
  no need to resubmit” copy; queue Next action shows `Processing…`/`Publishing…`; diff blockers
  link to the Diff tab.

#### Tests

1235 tests passing; `ruff check .` clean.

### 3.1.2 — 2026-12-16

#### Improved UI

- **Chronological queue:** `/queue` now defaults to newest-first (`created_at DESC, id DESC`),
  with a Sort selector for Newest first / Oldest first / Needs attention first; sort/filter state
  is preserved in the HTMX rows poll and pagination links.
- **Action locking & feedback:** edit/mapping forms are hidden (with a locked notice) once a job
  leaves the editable statuses, eliminating stale Save/Mapping buttons that returned 409.
  Successful actions redirect with a visible notice (`?notice=...`: saved/kept/re-queued,
  approved, rejected, scheduled, cancelled, rollback requested, diff retry); validation errors
  preserve submitted form values and checked warnings/deck type/date/time/reason.
- **Live panel refresh:** status polling carries the page's initial status; when the job status
  changes (worker or another tab), the server sends `HX-Refresh: true` so the whole job page
  reloads and action panels update/disappear. Page-level polls keep running while the page is
  open; non-page polls keep the existing 286 stop behavior.
- **Double-submit protection:** global submit handler marks forms submitting, prevents repeat
  submits, disables submit controls with “Working...”/`aria-busy`, and resets on `pageshow`/HTMX
  errors. Error alerts are scrolled into view and focused on load/swap. Notice/disabled-button
  styles added.

#### Tests

1230 tests passing; `ruff check .` clean.

### 3.1.1 — 2026-12-16

#### Improved

- **Export-first active-deck fetch:** `Portal.get_deck_rows` now uses the switch's async CSV
  export (`POST /rate-decks/{id}/rates/export?search=` → poll `GET /jobs/{id}` → download
  `GET /jobs/{id}/file`) and parses the exported CSV header aliases, replacing hundreds of paced
  `GET /rate-decks/{id}/rates` page requests with one export job + download. If export fails or
  returns unusable CSV it automatically falls back to the existing paced pagination.
  Configurable with `RATES_EXPORT_ENABLED=1`, `RATES_EXPORT_POLL_SECONDS=0.5`,
  `RATES_EXPORT_TIMEOUT_SECONDS=180`. Export parsing keeps rate text exact and reports progress
  every 10k rows for the UI.
- Timing telemetry records `portal export_deck_rows` with row count and export job id.

#### Tests

1224 tests passing; `ruff check .` clean.

### 3.1.0 — 2026-12-16

#### Added

- **Deck retention (`--prune-decks`)**: dry-run by default (`--yes` deletes), covering both
  switchportal and local archives. Switch decks: only decks recorded as Dumm-E-created (response
  ledger + job fallback) are considered; keeps the currently assigned deck, any deck referenced by
  a scheduled/pending or non-terminal job, plus the newest `DECK_KEEP_PER_TRUNK=4` Dumm-E decks per
  trunk; re-checks live assignments before each delete; unmapped/ambiguous decks are skipped.
  Local archives: per trunk keep the newest 4 deck jobs + non-terminal jobs, deleting older job
  archive files and `job_files` rows with a `files_pruned` audit event. Deck responses now record
  `trunk_id`/`trunk_name` for future ownership mapping.
- **Timing telemetry (`timing.py`)**: JSONL timing records for portal requests (by normalized
  endpoint), conversion stages, diff stages, publish upload/verify, dispatcher queue waits and
  worker ticks; size-rotated to `.1`; top operations shown on `/system` and summarized by
  `dumm_e.py --timing-report` (`TIMING_ENABLED`, `TIMING_LOG`, `TIMING_LOG_MAX_BYTES`).
  the performance notes record the baseline measurements and optimization guidance.
- **CI** already existed; unchanged from 3.0.5 (Ubuntu/Windows Python 3.11/3.13, Ruff + pytest).

#### Tests

1222 tests passing; `ruff check .` clean.

### 3.0.5 — 2026-12-15

#### Improved

- **General 429 throttling for safe portal calls:** `Portal._request` now retries `429` on
  retry-safe methods (GET/PATCH/DELETE/PUT) using a capped numeric `Retry-After` or bounded
  exponential backoff (`PORTAL_THROTTLE_BACKOFF_SECONDS=2`, `PORTAL_THROTTLE_MAX_WAIT_SECONDS=10`,
  up to `RETRY_ATTEMPTS=3`). Unsafe POSTs are not retried; login keeps its own 429 backoff.
- **Cache signature + pre-warm:** diff cache metadata now stores a deck signature from
  `get_deck` (`rate_count`, `prefix_count`, `updated_at`/`modified_at`, name/billing fields when
  present) and invalidates on any signature change (legacy list-format cache files still load).
  After upload verification (or resume) `job_publisher` pre-warms the cache for the new deck id
  from its converted CSV rows, so the first diff after activation avoids the paced fetch.
- **Worker startup cleanup:** `daemon.cleanup_stale_worker_state()` runs once at `run_forever`
  start: removes queued/running `job_progress:*`/`diff_progress:*` marks left by a killed worker,
  reclaims its `running` commands immediately, and logs a `worker_started` structured event.
- **CI:** existing GitHub Actions workflow (`.github/workflows/test.yml`, Ubuntu + Windows,
  Python 3.11/3.13, Ruff + pytest) gained manual `workflow_dispatch` and a 15-minute job timeout.

#### Tests

1212 tests passing; `ruff check .` clean.

### 3.0.4 — 2026-12-15

#### Improved

- **Background conversion with progress:** `daemon.ConversionDispatcher` converts received
  uploads in a daemon thread (single worker, duplicate-safe) so scheduled activations and
  commands are not blocked by large files. `job_runner.process_job(progress=...)` reports
  `converting`/`validating` file position/total; the job page and status poll show
  “Converting deck — file X of Y”. Direct `tick()` remains synchronous when no manager is given.
- **Retention and log rotation:**
  - `worker_log.emit` rotates `logs/worker.jsonl` to `.1` at `WORKER_LOG_MAX_BYTES` (5 MB).
  - `deploy/logrotate-dumm-e` template rotates the systemd-appended logs (copytruncate).
  - `pre-restore-*.db` safety copies rotate to `PRE_RESTORE_KEEP` (5).
  - `retention.py` + `dumm_e.py --cleanup-archive` (dry-run by default, `--yes` to delete) removes
    only unreferenced archive files older than `ARCHIVE_RETENTION_DAYS` (180); files referenced by
    any `job_files` row are never touched, and emptied subdirectories are pruned.
- **Restore safety guard:** `backup.restore_database` / `--restore-db` now refuses when a recent
  worker heartbeat or the local dashboard web port looks alive, unless `--force` is passed (in
  addition to `--yes`). `--force` is documented for emergency use only.

#### Tests

1205 tests passing; `ruff check .` clean.

### 3.0.3 — 2026-12-15

#### Fixed

- **Manual Retry diff:** when a diff stays unavailable/failed after automatic attempts, the Diff
  tab now shows **Retry diff** (`POST /jobs/{id}/diff/retry`). It validates `ready_for_review` +
  converted files, clears the diff summary/progress and logs `diff_retry`, so the worker computes
  the diff again without reconverting the deck.
- **Portal sign-in throttling:** `Portal.login()` retries `429` responses, honouring a small
  numeric `Retry-After` or bounded exponential backoff (`PORTAL_LOGIN_ATTEMPTS=3`,
  `PORTAL_LOGIN_BACKOFF_SECONDS=2`, `PORTAL_LOGIN_MAX_WAIT_SECONDS=10`), with a clear “sign-in is
  throttled” error if all attempts fail.
- **Worker session reuse:** `daemon.PortalSession` keeps one logged-in Portal session alive
  across worker ticks for the main loop and one for the diff thread (`run_forever`); idle ticks
  never log in, and session expiry is handled by the existing 401 re-auth. Sessions close on
  worker shutdown.

#### Tests

1196 tests passing; `ruff check .` clean.

### 3.0.2 — 2026-12-15

#### Improved

- **Persistent active-deck row cache:** rows are stored gzip-JSON per deck in
  `data/diff_cache` (`DIFF_CACHE_DIR`, 24h `DIFF_CACHE_SECONDS`), surviving worker restarts and
  reused across jobs. Entries are invalidated when the deck's `rate_count` changes or the cache
  expires/corrupts, and expired files are pruned.
- **Non-blocking rate diffs with progress:** `daemon.DiffDispatcher` runs diffs in one background
  daemon thread, so uploads, scheduled activations and commands are no longer blocked by a long
  active-deck fetch. Progress (`queued` → `running`, rows read → `computed`/`unavailable`) is
  stored per job and shown on the job progress panel and Diff tab; the status poll returns 200
  while computing and auto-refreshes the job page when the diff finishes. A late diff is skipped
  if the job was re-queued/rejected while it was running.
- **Cheaper re-queue:** saving Understood only re-queues when trunk, effective date or billing
  cycle actually changed; confirmation-only edits keep `ready_for_review` and the existing diff.
  Confirming an unchanged mapping on a ready job likewise keeps the preview/diff (a changed
  mapping still re-queues). Audit events record `requeued: true/false`.

#### Tests

1191 tests passing; `ruff check .` clean.

### 3.0.1 — 2026-12-15

#### Fixed

- **Rate-deck diff 429 on large active decks:** the portal caps `/rates` pages at 500 rows and
  allows 120 requests/min per key. `PAGE_SIZE=200` needed ~1,170 GETs for the 233,990-row active
  deck #247, so every diff failed with `429` and blocked approval. Now:
  - `Portal.PAGE_SIZE = 500` (portal max).
  - Rates page requests are paced (`RATES_MIN_INTERVAL_SECONDS=0.55`, ~109/min < 120/min).
  - Active-deck rows are cached in the worker for `DIFF_CACHE_SECONDS=300` and expired entries
    are evicted.
  - An unavailable diff auto-retries after `DIFF_RETRY_SECONDS=60`, up to
    `DIFF_RETRY_ATTEMPTS=3` total attempts; re-queueing resets it.
  - The diff refreshes the worker heartbeat while paging so long fetches do not show a false
    stale worker.
- **Recovered job #15:** its diff computed against active deck #247
  (`new 217`, `increase 233,966`, `decrease 15`, `unchanged 9`, `terms_changed 233,990`,
  `prefix_count 234,207`) and approval is unblocked.

#### Tests

1180 tests passing; `ruff check .` clean.

### 3.0.0 — 2026-12-15

Production target: Linux VPS (`https://dumm-e.autovoiceintegration.com`) behind nginx/TLS, with
`dumm-e-web.service`, the continuous `dumm-e-worker.service`, and the nightly
`dumm-e-backup.timer`.

#### Highlights

- **CLI safety invariants:** live rate diff against the active deck, create-deck intent log,
  read-back verification after assignment/rollback, formula-injection guard, Full-vs-Delta
  warning, high-rate warning, per-trunk billing-cycle memory, CSV run-log audit export, golden
  data tests.
- **Dashboard D0–D6:** authenticated FastAPI/Jinja/HTMX shell; queue, trunks, upload/archive
  with duplicate detection; job processing, Understood, Preview, Files, History; rate diff tab
  against the switch's active deck; approve/reject with warning and Full-vs-Delta acknowledgement;
  worker create/upload/verify; UTC schedule/replace/cancel; read-back activation; typed-confirm
  rollback; learning (carrier-scoped header profiles, column-mapping editor with live preview and
  transforms, scoped aliases); audit page.
- **D8 hardening and polish:** migration 003 keep/disable review prompts for learned rows after
  rejection/rollback; aliases marked informational; 24h missed-schedule policy; verified online
  SQLite backup/rotate/restore with CLI flags and nightly user timer; best-effort Slack/Discord/
  webhook/Telegram failure/rollback notifications; structured JSONL worker logs with `job_id`
  and `/system` event view; accessibility/mobile pass (skip link, focus states, 360px, dark mode,
  reduced motion, HTMX alert focus); real dashboard screenshots and operator guide; recorded
  accessibility/page-weight checklist (HTML ≤ 13.7 KB, static 19.6 KB gzip, 9–13 ms renders).
- **Migrations:** `001_init`, `002_learning`, `003_review`. Schema versions `[1, 2, 3]` verified
  live on the VPS.
- **Live verification (2026-12-15):** production domain healthy; backup → verify → restore
  round-trip completed with services stopped; backup timer enabled and run; live test deck cycle
  create/upload/activate/rollback/cleanup on BTCL TNT TRUNK (trunk restored to #250); mapping learn
  → skip → disable cycle; structured log and missed-schedule checks; test data cleaned up.

#### Deferred / out of scope

- **D7 / M7 / M9:** email ingestion and AI mapping helper remain out of scope (CLI-first product;
  no email reader, no LLM).
- **Windows verification/handover:** skipped for the main branch — the Linux VPS is the production
  target. Windows Task Scheduler/tray scripts remain for local desktop use.

#### Tests

1173 tests passing; `ruff check .` clean.
