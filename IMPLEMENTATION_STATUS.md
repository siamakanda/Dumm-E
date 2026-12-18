# Dumm-E CLI — Implementation Status

Living record of what is built, what is verified, what is left, and what could come next.
Companion to `AGENTS.md` (the product spec) and `ARCHITECTURE.md` (how the modules fit).

> Release-by-release entries are kept for history; where older ones conflict with a later release,
> the latest section (currently §2.40, 3.13.0) is authoritative.

**Last updated:** 2026-12-18 · branch `main` · version `3.13.0` · **1391 tests passing**

---

## 1. Where it stands

Dumm-E CLI converts a carrier's rate-deck file into the SBC switch's template and uploads it as a
live rate deck, with a separate scheduled-assignment step. It runs on a Windows terminal and on a
headless Linux server, with the same code and the same commands.

| | |
|---|---|
| Application | 16,679 lines across 72 Python files (+ webapp/ templates & static) |
| Tests | 19,166 lines, 1391 tests, ~110 s |
| Dependencies | pandas, numpy, openpyxl, requests, python-dotenv (offline except `portal.py`); dashboard: fastapi, uvicorn, jinja2, itsdangerous, python-multipart, vendored HTMX |
| Storage | SQLite store (`data/dumm_e.db`: assignments + jobs/commands), JSONL audit logs, `state.json` for last choices |
| Platforms | Linux VPS production target (continuous systemd user service, nginx/TLS, nightly backup timer); Windows Task Scheduler/tray scripts remain for optional local desktop use |

Nothing in the test suite touches the live portal — `tests/conftest.py` redirects every persistent
path to a temp directory, so tests cannot pollute real data.

---

## 2. Implemented — by area

### 2.1 Reading carrier files (`cleaner.py`, `inputs.py`)

- **Formats:** CSV, XLSX, ZIP. Legacy `.xls` is **refused at the door** with
  `unsupported file type (use CSV, XLSX or ZIP)` rather than failing inside pandas (needs `xlrd`,
  which is not a dependency).
- **Mess handling:** UTF-8 BOM, UTF-16, `cp1252`, `latin-1`; `#` comment lines — *including a
  header written as a `#` line* (Fractel); fully blank `,,,` rows; Excel artefacts
  (`1201200.0` → `1201200`, `1E-05` → `0.00001`); whitespace trimmed everywhere.
- **Ambiguity is settled, not guessed.** Several CSVs in a zip, or several sheets in a workbook:
  interactively you pick from a menu; headless raises `UnknownLayout` naming every candidate.
  Single candidates never prompt, so the common case is unchanged.
- **Damaged input:** a row wider than the header is an error, not a silent truncation — the tail is
  how a rate disappears.
- **Drop folder:** `inbox/` is scanned when no files are named, so a double-click never asks for a
  path.

### 2.2 Conversion (`mapper.py`, `validator.py`, `dates.py`, `domain.py`)

- Template header enforced exactly, in order; `destination` always the literal `NANPA`.
- `indeterminate_rate` falls back to `MAX(inter, intra)` compared as `Decimal`, emitting the
  *original text* of the larger value.
- Bare 6-digit NPANXX get `1` prepended; every other prefix is left alone for the validator to flag.
- Rates stay **exact text** end to end — `0.0012` never round-trips through a float.
- A per-minute rate above `MAX_RATE_WARN` (default `0.50`) is a `high_rate` warning — usually a typo
  or the wrong carrier file.
- 9 `_check_*` functions emitting **17 distinct issue codes** (12 errors, 5 warnings):

  | level | code | meaning |
  |---|---|---|
  | error | `header_mismatch` | output header is not the template |
  | error | `missing_columns` | a required column is absent |
  | error | `empty_deck` | no data rows |
  | error | `bad_prefix` | prefix is not digits |
  | error | `duplicate_prefix` | the same prefix twice |
  | error | `bad_rate` | rate is not numeric, or negative |
  | error | `empty_rate` | a required rate is blank |
  | error | `bad_int_field` | init/increment is not a positive integer |
  | error | `bad_connect_fee` | connect fee is not sane |
  | error | `bad_grace_time` | grace time is not sane |
  | error | `formula_injection` | a cell starts with `= + - @` and is not a number |
  | error | `bad_effective_date` | the date does not parse |
  | warn | `prefix_length` | digits, but not 7 starting with `1` |
  | warn | `missing_effective_date` | no date in the file or from the human |
  | warn | `partial_effective_date` | some rows have a date and some do not |
  | warn | `high_rate` | a per-minute rate exceeds `MAX_RATE_WARN` (default 0.50) |
  | warn | `past_effective_date` | the resolved date is before today |
  | warn | `delta_as_full` | the new deck covers <70% of the active deck's prefixes |

  (`delta_as_full` is added by the rate diff, not the pipeline's own pass.)

  Errors block the upload; warnings are printed and confirmed interactively.
- Carrier date formats recognised: ISO, `%m/%d/%Y`, `%m/%d/%y`, `%m/%d/%Y %H:%M`, Fractel's
  `#`-header UTC form.

### 2.3 Publishing to the switch (`publish.py`, `portal.py`)

- Creates a deck named `[Carrier Trunk] MM/DD/YYYY` with **"Use LRN for billing"** ticked; the raw
  API response is appended to `data/deck_responses.jsonl`.
- **Never a duplicate:** an existing deck of the same name is found, and you choose reuse or abort.
  Reusing a deck that already holds rates warns that the import inserts, so re-uploading duplicate
  prefixes duplicates rows; the reuse must be confirmed explicitly, and non-interactive runs abort.
- **Preview first:** `--dry-run` converts, validates and writes the CSV(s), prints the full Run
  Summary, and stops before logging in, creating a deck, uploading, scheduling or archiving.
- **Deletes an orphan:** a deck created in this run whose upload failed is removed again, so no
  empty deck is left billing-adjacent.
- **Verifies the import.** The row count of the file actually written is compared to the switch's
  `imported`. `errors == 0` is not proof of a full import, so a shortfall fails the run, keeps the
  deck (not empty; deleting it would destroy the evidence) and leaves the sources unarchived for a
  re-run.
- **Verifies the reload.** An explicit `reload_pushed: false` warns on both deck creation and
  assignment — the change is stored but may not be live. Absent means unknown, not failure.
- Sources are archived to `inbox/processed/` only after a fully clean upload.

### 2.4 Scheduled assignment (`scheduling.py`, `assignments.py`, `worker.py`)

- A **separate, explicit step** after upload — never automatic.
- **Date and time**, both pre-filled (deck's effective date, current clock time) and both validated
  so a typo re-prompts. The picker speaks **local** time and converts once to the queue's UTC
  instant; the confirmation shows both zones.
- `--assign-date` alone still means 00:00 UTC, so existing automation keeps its meaning.
- Queue in SQLite (WAL, short transactions) so CLI and worker can share it; audit to
  `data/assignments.jsonl`.
- Worker retries with exponential backoff (up to 3 attempts), reclaims jobs from a crashed run, and
  skips a trunk already pointing at the deck. A claim is guarded per trunk, so two workers cannot
  PATCH one trunk concurrently; a stale worker cannot overwrite a reclaimed attempt.
- The same deck cannot be queued twice on one trunk while a job is active; a running job cannot be
  cancelled or rescheduled. Audit writes and source archiving are warnings, not run-killers.
- **Rollback.** A completed assignment records the trunk's prior deck; rolling back restores it — or
  *clears* the field when the trunk had none. `previous_captured` distinguishes "had no deck" from
  "never looked", which is what makes an old row safe to refuse rather than mis-restore. It
  refuses when the job never completed, when nothing was captured, or when the trunk has been
  re-pointed since.
- **Retry** a failed job from the panel with one action.

### 2.5 Worker supervision (`scheduler.py`, `systemd_timer.py`, `worker_schedule.py`)

- One interface, two backends, chosen by `backend()`: `schtasks` on Windows, a **systemd user timer**
  on Linux. Nothing else in the codebase branches on OS.
- **Configurable interval:** `(5, 10, 15, 20, 30, 60, 120)` minutes, translated to
  `/SC MINUTE /MO 15` or `OnCalendar=*-*-* *:00/15:00` by pure functions. `normalise()` snaps any
  stray value to an allowed slot, so a hand-edited state file cannot produce a schedule the
  backends cannot express. Persisted in `state.json`; changing it reinstalls so the change actually
  takes effect.
- Reads back **real** health: registered, enabled, last run, last exit code, next run, and the
  interval actually in force (read from the unit file, not from saved state).
- Surfaces the logout trap on both platforms: Windows `interactive only`, Linux missing
  `loginctl enable-linger` — a timer that dies at logout must never look healthy.
- The systemd unit prefers the project `.venv`, quotes paths with spaces, appends worker output to
  `logs/scheduler.log`, and reports an unreachable user D-Bus as an actionable error.
- A non-US Windows regional date format is reported as a locale problem, not “never ran”. Windows
  remains the interactive/dev target; the Linux VPS is the unattended worker.
- **`--test-worker` / Worker Settings → Test Worker:** a read-only self-check covering scheduler
  present, installed, enabled, survives logout, next run, interval matches, Windows launcher
  present, an active TUI/tray session, queue readable, and a real portal login. Non-zero exit when
  anything fails, so it doubles as a health probe over SSH.
- **`--status`:** a lighter, plain-line probe for scripts and SSH — health, next run, interval and
  whether a TUI/tray session is active; exit 0 only when the worker is healthy. `--status --json`
  emits the same as one machine-readable object (same exit code). Same read-only behaviour as
  `--test-worker` minus the checks.
- **Windows tray lifecycle:** closing the panel starts a tray icon. The tray holds
  `data/session.lock`; on **Windows only**, `--run-scheduled` skips (`skipped no active TUI/tray
  session`) when neither the panel nor the tray is alive. A headless Linux host has no tray to hold
  it, so `session_lock.required()` is false there and the systemd timer runs unattended. Tray → Quit
  stops the background worker; Tray → Open Control Panel hands the lock back to the panel.

### 2.6 The interface (`ui.py`, `prompting.py`, `dumm_e.py`, `report.py`)

- Boxed control panel: banner with version and context, a Status panel and an Options panel sharing
  one width, a full-width selection bar, and a footer advertising only bindings that work
  (arrows/`j`/`k`, Home/End, 1-9, Enter, `Q`, `H`/`?`).
- Adds no dependencies: box glyphs, colour and a spinner are hand-rolled, and everything degrades to
  plain ASCII when the terminal cannot render it, the output is piped, or `NO_COLOR`/`DUMME_PLAIN`
  is set. Piped runs contain **no** escape codes.
- Screen clears and repaints per refresh, but pauses first so a run log stays readable. Both are
  no-ops without a live TTY, so a piped `--menu` never blocks.
- **The run summary shows the first five converted rows** exactly as they will be uploaded — a row
  count is not reviewable.
- **First-run setup.** With credentials missing, the app says so before asking for files or a trunk
  and names the exact `.env` line to edit. There is **no in-app login** — credentials are edited by
  hand so a typo cannot overwrite a working password. Scoped to interactive conversion runs only;
  `--run-scheduled`, `--test-worker`, `--status`, `--list-assignments` and friends are never blocked
  behind a prompt.
- **Failures are visible.** Failed assignments appear in the Status panel with a `[FAIL]` badge, and
  the menu note leads with them. Previously a job that failed three times showed "Pending none".
- **Terminology is capitalised** in titles, labels and status values; `▸` prompt questions stay
  lowercase.
- **Billing cycle is remembered per trunk** — each trunk's last answer is listed first and
  pre-selected, so a repeat run is one Enter; an unseen trunk falls back to the global value.
  `--billing-cycle` overrides without teaching.
- `--version` prints one plain line.

### 2.7 Performance and correctness fixes made along the way

| Fix | Why it mattered |
|---|---|
| `_migrate` no longer writes `user_version` when already current | 75 ms fsync **per queue read**, against a 0.15 ms SELECT. `connect()` runs on every repaint: 83 ms → 2 ms |
| Panel snapshot cached for 1 s, invalidated after every action | a burst of repaints cost one read, not one each; a repaint after your click always re-reads |
| Import count uses `csv.reader`, not newlines | a quoted field may contain a newline (`"NANPA\nNORTH"`); line counting failed a *good* upload |
| `--assign-date` alone still means 00:00 UTC | an existing script must not silently shift by the machine's offset |
| Worker logs one timestamped line | `logs/scheduler.log` was a wall of identical banners with no times |
| Publishing gates on `has_errors`, not `written_paths` | "we wrote something" is not the claim "it is valid"; a Conversion carrying both files and an error would have been published |
| The pipeline enforces that invariant itself | the second validation (after date stamping) could no longer stop the run; now it can, so no caller has to remember |
| Task Scheduler result codes are translated | the live log showed `last run failed (code -2147020576)`; the same fact now reads `was refused by Task Scheduler - it only runs while you are logged in` |

---

### 2.8 Live Windows acceptance (2026-12-10)

- `--dry-run` on the BLC fixture: 5 rows, preview, past-date warning, no portal write.
- Live upload to **BTCL TNT TRUNK** only: created deck **248** `BTCL TNT 12/31/2027`,
  imported 2/2 rates, assigned the trunk from its previous deck **246**, rolled back to 246, then
  deleted deck 248. Trunk ended back on 246.
- Session lock: `--run-scheduled` logs `skipped no active TUI/tray session` with no panel/tray;
  while the tray process is alive it runs normally. Tray process start/stop held and released
  `data/session.lock` correctly.
- Closing the panel spawns the tray daemon; `run.bat` no longer pauses on a clean TUI exit.

### 2.9 PROJECT_PLAN safety invariants adopted (2026-12-14)

`PROJECT_PLAN.md` (on `main`) describes a larger web/worker architecture and the email/LLM paths
`AGENTS.md` rules out. Only its safety invariants that fit the CLI were adopted; `AGENTS.md` remains
the source of truth.

| Invariant | Implementation |
|---|---|
| **I4** — diff against the switch's live deck | `diff.py` + `portal.get_deck_rows`; printed as `Rate Diff vs Active Deck`, `--no-diff` opts out. Rate math is `Decimal`; the largest moves are shown. Read-only and advisory. |
| **I6** — read back after activation | `worker._verify_assigned` requires the trunk to point at the deck after the PATCH; rollback also reads back before stamping. A silent switch no-op fails the job. |
| **I5** — intent record, no duplicate decks | `operations.py` writes a `pending` `create_deck` line before the create; `publish` resumes the existing deck instead of creating a second one. |
| **4.2 #10** — CSV/formula injection | `validator._check_formula_injection`: `= + - @` that is not a number is an error. |
| **4.6** — Full vs Delta | `diff.delta_warning` raises `delta_as_full` when the new deck covers <`PREFIX_COUNT_FULL_WARN` (70%) of the active prefixes. |
| **4.4** — high-rate warning | `validator._check_high_rate` warns (`high_rate`) on a per-minute rate above `MAX_RATE_WARN` (default 0.50). |
| **§4.3** — `status --json` | `_status(as_json=True)` prints one machine-readable object with the same exit code. |
| **§11** — golden dataset | `tests/golden/**` + `test_golden.py` convert every real fixture byte-for-byte; BLC's verified rows are re-asserted. |

New tests: `test_diff.py`, `test_operations.py`, `test_golden.py`, plus read-back cases in
`test_assign.py`/`test_rollback.py`, diff cases in `test_dumm_e.py`, formula cases in
`test_validator.py`, and `get_deck_rows` in `test_portal.py` — 64 added (858 → 922); the dashboard
foundation adds 62 more (→ 984), D1 adds 23 more (→ 1007), D2 adds 40 more (→ 1047), D3 adds
13 more (→ 1060), D4 adds 31 more (→ 1091), D5 adds 22 more (→ 1113), D6 adds 25 more
(→ 1138), D8 adds 35 more (→ 1173), the 3.0.1 diff rate-limit hotfix adds 7 more (→ 1180), and
the 3.0.2 polish increment adds 11 more (→ 1191), the 3.0.3 gap-closure patch adds 5 more
(→ 1196), the 3.0.4 retention/conversion patch adds 9 more (→ 1205), the 3.0.5 resilience
patch adds 7 more (→ 1212), 3.1.0 deck-retention/profiling adds 10 more (→ 1222), 3.1.1
export-first active-deck fetch adds 2 more (→ 1224), 3.1.2 UI smoothing adds 6 more (→ 1230),
3.1.3 loading/activity indicators add 5 more (→ 1235), 3.2.0 responsiveness/ui-order
adds 5 more (→ 1240), 3.3.0 input gate/task pages adds 9 more (→ 1249), and 3.3.1 review
follow-ups add 6 more (→ 1255), 3.4.0 portal probe/route split adds 7 more (→ 1262),
and 3.5.0 ZIP extraction/merge adds 3 more (→ 1265), 3.6.0 security/data-safety hardening adds
39 more (→ 1304), 3.7.0 dashboard UI/global learning adds 28 more (→ 1332), 3.8.0
web/security logging adds 15 more (→ 1347), 3.9.0 immediate activation/rollback deck
deletion adds 11 more (→ 1358), 3.10.0 uploaded/scheduled discard adds 4 more (→ 1362), and
3.11.0 deploy/audit/polling hardening adds 8 more (→ 1370), 3.12.0 discard failure/ownership/
backup durability adds 10 more (→ 1380), and 3.13.0 self-test/retention/backup durability adds
11 more (→ 1391).

**Live verification (2026-12-14, read-only):** against **BTCL TNT TRUNK** (id 87), active deck #250
`BTCL TNT 12/13/2026` (29,479 rates). `get_deck_rows` returned all 29,479 rows in ~43 s with money
as strings; the diff of the BLC fixture reported 5 new / 29,479 removed / 0 changed and fired
`delta_as_full` at 0.02% coverage. Nothing on the switch was changed.

**Live end-to-end (2026-12-15, BTCL TNT TRUNK only):** converted the ANI fixture (13 rows) →
created deck **252** `BTCL TNT 12/31/2028` → uploaded and verified 13/13 rates → diffed against
#250 → queued a schedule → worker assigned and read-back confirmed #252 → rolled back and read-back
confirmed #250 → deleted deck 252. Final state: trunk on #250, test deck gone. Audit written to
`operations.jsonl`, `deck_responses.jsonl`, `assignments.jsonl`, and the queue row marked done and
rolled back.

**Production VPS (2026-12-15):** `loginctl enable-linger root`, systemd user timer installed
(`dumm-e-assignments.timer`, hourly, enabled) and the service was triggered manually: it exited 0
and logged `ran nothing due`. `--test-worker` reports every check OK (exit 0), `--status` exit 0.
This host exposed the session-lock bug: the gate used to skip *all* Linux runs because no tray holds
the lock; it is now Windows-only (`session_lock.required()`).

### 2.10 Dashboard foundation (DASHBOARD_PLAN D0, 2026-12-15)

Owner decision: expand the CLI with the dashboard, adapting `DASHBOARD_PLAN.md` to the flat-module
repo (no `dummy/` rename); this supersedes AGENTS.md's "no web UI" line for the dashboard shell.
Notes: `docs/DASHBOARD_NOTES.md`.

- **Store:** `db.py` + `migrations/001_init.sql` sharing `data/dumm_e.db` (own `schema_migrations`,
  coexists with `assignments.py`). Tables: `settings`, `carriers`, `carrier_domains`, `trunks`,
  `jobs`, `job_files`, `job_events`, `commands`, `job_diff_summary`, `job_diff_rows`,
  `job_validation_findings`.
- **State machine:** `jobs.py` — single `ALLOWED_TRANSITIONS` table, transactional `transition`
  with a `job_events` audit row, failure reason handling, file/event helpers.
- **Commands:** `commands.py` — web→worker queue (`sync_trunks`, `rollback`), atomic claim, finish,
  stale reclaim.
- **Continuous worker:** `daemon.py` (`dumm_e.py --worker`) — heartbeat in `settings` via
  `health.py`, due assignments via existing `worker.run_due`, command handlers (`sync_trunks` via
  `directory.py`, `rollback`), quiet logging, per-tick error isolation. Linux supervision switched
  from the hourly timer to the long-running `dumm-e-worker.service` (`Type=simple`, Restart on
  failure); legacy timer retired. Windows keeps Task Scheduler. `--test-worker`/`--status` read the
  service state (+ heartbeat check in the self-check).
- **D0 web shell (`webapp/`):** FastAPI + Jinja2 + vendored HTMX (no CDN/no SPA), single-operator
  scrypt login (`--hash-password`), signed 12 h session cookie (`SameSite=Strict`, secure flag from
  `.env`), per-session CSRF (header + form), per-IP login throttle (5 fails/15 min → 429), security
  headers (CSP, nosniff, referrer policy, no-store), `/login`, `/logout`, `/healthz`, `/system`
  (worker pill + down banner, DB/disk/version), error pages, no inline scripts/styles.
- **Tests (+62: 922 → 984):** `test_db`, `test_jobs`, `test_commands`, `test_health`, `test_daemon`,
  `test_web_security`, `test_web_shell`; `test_systemd_timer`/`test_scheduler`/`test_worker_check`
  updated for the continuous service.
- **Live VPS (2026-12-15):** `dumm-e-worker.service` replaced the hourly timer (active, fresh
  heartbeat); `dumm-e-web.service` runs uvicorn on `127.0.0.1:8000` behind nginx + Let's Encrypt
  for `https://dumm-e.autovoiceintegration.com`; `/healthz` 200, unauth `/system` → login, logged-in
  `/system` shows Worker OK. `--test-worker` all OK; `--status` exit 0. Dashboard login credentials
  are in root-only `data/dashboard_login.txt` (mode 600, git-ignored).
- **Subsequent increments:** dashboard D0–D8 complete (including learning D6 and hardening D8);
  D7 email/AI (M7/M9) remains deliberately deferred and out of scope for this CLI-first product.

### 2.11 Dashboard D1 — queue, trunks, upload (2026-12-15)

- **Queue (`/queue`):** attention-ordered (needs_input/failed → ready_for_review →
  scheduled/uploaded → rest), filter by status (multi), trunk, free-text search (id, carrier, trunk,
  file name), server-side pagination (100/page, max 500), status badges + next-action links,
  HTMX row polling every 10 s via `/queue/partial/rows` (filters preserved; works without JS).
- **Trunks (`/trunks`):** list synced carriers/trunks with active deck + synced_at; **Sync now**
  enqueues a `sync_trunks` command (POST + CSRF); latest sync status shown. Worker executes it.
- **Upload (`/upload`):** multi-file CSV/XLSX form, synced-trunk selector, size cap
  (`MAX_UPLOAD_MB`=50) and extension whitelist; streams to a staging directory while hashing;
  archives to `data/archive/<yyyy>/<mm>/<sha16>_<safe-name>`; duplicate SHA-256 on a non-failed job
  shows a confirm prompt ("Upload anyway"); creates one `received` job per submission with all
  files as `job_files` (no switch calls from web). Drag-drop in `app.js`.
- **Job page (minimal):** `/jobs/{id}` shows status, trunk, files, and event history — the link
  target from the queue until D2 adds the tabs.
- **Store helpers:** `uploads.py` (validate/safe-name/archive path/streaming hash/sha16 archive/
  duplicate query), `directory.get_trunk`, `jobs.queue_jobs`, `config.ARCHIVE_DIR`.
- **Tests (+23: 984 → 1007):** `test_uploads`, `test_queue_store`, `test_web_d1`.
- **Live VPS (2026-12-15, HTTPS):** signed in, pressed Sync now → worker executed `sync_trunks`
  (done, trunks listed), uploaded a CSV → job created + archived + shown in queue/job page/partial,
  duplicate upload showed the confirm prompt; test job and archived file cleaned up afterwards.

### 2.12 Dashboard D2 — job processing, Understood, Preview, Files, History (2026-12-15)

- **Job runner (`job_runner.py`):** the continuous worker picks up `received` jobs, reads the
  original file(s) with `cleaner`, converts with `mapper.to_template`, validates with `validator`,
  resolves effective date/billing cycle (CSV value else job/default), writes converted CSV(s) to
  `data/archive/<yyyy>/<mm>/<jobid>_<n>_<stem>.converted.csv`, stores findings in
  `job_validation_findings` (with row refs + converted `file_id`), stores extracted fields with
  provenance in `jobs.extracted_json`, and moves the job to `ready_for_review` (or `needs_input`
  with a stored reason for unknown layouts, several dates, missing files). Reprocessing replaces
  old converted files and findings. `ready_for_review → received` added for re-queue.
- **Status panel (`/jobs/{id}/partial/status`):** 10-step progress list, 5 s HTMX polling, polling
  stops with HTTP **286** for waiting/terminal statuses; failed jobs show `failure_reason` + Retry
  (POST `/jobs/{id}/retry`, CSRF, 409 for non-retryable states).
- **Job tabs:** **Understood** (extracted table with source/confidence + edit form for
  trunk/effective date/billing cycle + "Confirm billing cycle" checkbox; saving marks fields
  operator-sourced, logs `understood_saved` and re-queues), **Preview** (summary, findings with
  row refs + "show rows" link, streamed paginated converted rows with file selector for multi-file
  jobs, page beyond/100k budget), **Files** (authenticated downloads with CSRF-free GET; CSV
  downloads sanitize formula cells), **History** (audit events). Old minimal `jobs/detail.html`
  removed.
- **Store helpers:** `preview.py` (streamed CSV paging with optional total hint),
  `jobs.update_job_fields`, `jobs.log_event`, `jobs.replace_findings`/`list_findings`,
  `jobs.remove_files_by_role` (clears dependent findings first to respect the FK).
- **Tests (+40: 1007 → 1047):** `test_job_runner`, `test_preview`, `test_web_d2`; D1/daemon/jobs
  tests updated.
- **Live VPS (2026-12-15, HTTPS):** uploaded a CSV → worker converted it → Understood showed
  carrier/date/source → status partial while waiting returned 286 → Preview showed rows + `0.0070`
  → edited effective date + confirmed billing cycle → re-queued → worker reprocessed (2027-02-02)
  → converted CSV downloaded → test job/files cleaned up.

### 2.13 Dashboard D3 — rate diff against the switch's active deck (2026-12-15)

- **Diff runner (`diff_runner.py`):** the worker compares converted CSV(s) against the trunk's
  currently assigned deck (`portal.get_trunk_active_deck_id` + `portal.get_deck_rows`, which now
  also fetches connect_fee/init_duration/increment/grace_time) and persists `job_diff_rows`
  (new/removed/increase/decrease/unchanged/unchanged_rate_changed_terms, old/new rates, signed
  `% inter` as Decimal text) + `job_diff_summary` (counts incl. prefix/active prefix counts,
  average % change per rate column, billing-term change count, active deck id, computed_at).
  Unreadable active deck stores `{unavailable:true, error}`; no deck assigned marks all prefixes new.
  Diff is cleared and recomputed when a job is re-queued.
- **Daemon:** after processing received jobs, any `ready_for_review` job without a summary gets its
  diff computed in the same portal session.
- **Diff tab (`/jobs/{id}/diff`):** header naming the active deck/trunk + computed_at (UTC), summary
  cards, average % change, Full-vs-Delta amber banner below `PREFIX_COUNT_FULL_WARN`, red banner +
  approval-block note when the active deck was unreadable; filter chips (All/New/Removed/Increase/
  Decrease), prefix search, prefix/% sort toggle, server-side pagination (100/page),
  up/down arrows + text + colour. **`/jobs/{id}/diff.csv`** downloads the full diff as
  formula-guarded CSV.
- **Shared CSV guard:** new `csvsafe.py` used by export, downloads and diff CSV.
- **Tests (+13: 1047 → 1060):** `test_diff_runner`, `test_diff_store`, `test_web_d3`; daemon/portal
  tests updated. 100k-row diff query and page render stay under the 300 ms budget.
- **Live VPS (2026-12-15, HTTPS):** uploaded a test CSV → worker converted and diffed against the
  real active deck #250 (~29k prefixes) → Diff tab showed header, cards, Full-vs-Delta banner, rows
  and download link → filter and `diff.csv` worked → test job/diff/archive cleaned up.

### 2.14 Dashboard D4 — approve/reject and worker publish/verify (2026-12-15)

- **Approve/Reject panel** (dedicated Review page since 3.3.0; only for `ready_for_review`): deck-type radios
  (full replacement / delta, no default), warning acknowledgement checklist, Full-vs-Delta
  acknowledgement checkbox when below the coverage threshold, summary sentence
  ("Create deck … for trunk … with N rows, LRN billing ON."), Approve and Reject forms, blockers
  listed in red.
- **Server-side approval rules (`approvals.py`, POST `/jobs/{id}/approve`):** 409 unless status is
  `ready_for_review`; blocks (400) on validation errors, any unacknowledged warning, missing/invalid
  deck type, unconfirmed billing cycle, unavailable/missing rate diff, unacknowledged
  Full-vs-Delta warning, missing effective date/trunk, no converted rows. On success stores deck_type, deck name (`[Trunk] MM/DD/YYYY`), approved_by/at,
  acknowledges warnings and transitions to `approved` with audit. Reject requires a reason and moves
  to `failed` with `Rejected: <reason>` (no separate rejected state). CSRF required.
- **Worker publish (`job_publisher.py`):** the continuous worker takes `approved` jobs: intent log
  (`operations.jsonl`, job-scoped) → reuse-or-create deck (`lrn_billing=True`, name collision →
  `needs_input`, returned-name mismatch → `needs_input`) → upload converted CSV(s) → verify
  imported count and switch deck `rate_count` against expected rows (row drop/error → `failed` with
  reason) → `uploaded` with audit events. Resumes a pending create; skips re-upload when the deck
  already holds the expected rows. No trunk assignment here (D5).
- **Status/polling:** `approved` keeps polling (200); `uploaded` is now a polling stop (286).
- **Portal:** `get_deck_row_count(deck_id)`.
- **Tests (+31: 1060 → 1091):** `test_job_publisher`, `test_web_d4`; daemon test for approved publish.
- **Live VPS (2026-12-15, HTTPS, BTCL TNT TRUNK only):** uploaded a 2-row CSV → worker converted +
  diffed → confirmed billing cycle via Understood → approve panel unblocked → approved → worker
  created deck **253** `BTCL TNT 02/02/2027`, uploaded and verified 2/2 rates → status `uploaded`
  (partial 286) → test deck **253 deleted**, local job/files/diff cleaned up; trunk stayed on #250.
  Full-vs-Delta acknowledgement was also live-verified: approve without it returned 400 and left the
  job `ready_for_review`.

### 2.15 Dashboard D5 — schedule, cancel, rollback, activation (2026-12-15)

- **Assignments queue:** `job_id` column (schema v3 migration), `schedule_job()` with atomic
  cancel+create replacement (pending on trunk blocks unless `replace_existing`; running blocks
  always), `pending_for_trunk()`.
- **Schedule panel** (dedicated Schedule page since 3.3.0; for `uploaded`/`scheduled`): UTC date+time inputs, live UTC echo via
  `/jobs/{id}/partial/schedule-echo` (`Will activate at ...Z (in ...)`), current UTC, trunk, deck
  name/id, last-synced active deck, existing-pending warning naming the job+time, Replace existing
  schedule checkbox, Cancel schedule while pending. POST `/jobs/{id}/schedule` enforces 409 state
  guard, 400 past/too-soon (<2 min)/malformed, replacement semantics (old linked job back to
  `uploaded`), job → `scheduled` with audit. POST `/jobs/{id}/schedule/cancel` cancels pending only
  and moves the job back to `uploaded`.
- **Worker activation:** when an assignment linked to a dashboard job finishes and passes readback,
  the job records the real `previous_deck_id` and moves `scheduled → active` (audit `activated`).
- **Rollback panel** (active jobs): shows deck to be restored, reason + typed `ROLLBACK`,
  enqueues exactly one `commands` rollback row (`job_id` + reason; duplicate/double-click → 409);
  pending note shown. Worker executes `worker.rollback_job` (readback verified), then moves the job
  `active → rolled_back` with audit (actor = requester). 409 for non-active jobs.
- **System page:** recent 20 worker commands (kind/job/status/requested/finished).
- **Tests (+22: 1091 → 1113):** `test_schedule_store`, `test_web_d5`; daemon tests for linked-job
  activation and job-scoped rollback command; assignments migration test updated.
- **Live VPS (2026-12-15, HTTPS, BTCL TNT TRUNK only):** uploaded/approved a 2-row deck (deck **255**
  `BTCL TNT 07/07/2027`) → scheduled a UTC activation → worker activated it, trunk read back #255
  and job `active` with previous #250 → status partial 286 → UI rollback with typed confirmation →
  worker restored trunk to **#250** and job `rolled_back` → deck 255 deleted, local rows/files
  cleaned up. Trunk ended on #250.

### 2.16 Dashboard D6 — learning, mapping editor, audit (2026-12-15)

- **Migration `002_learning.sql`:** `jobs.column_map_json` / `jobs.transforms_json`,
  `trunk_alias` (CHECK carrier_id or sender_domain — never global) and `header_profile`
  (carrier-scoped, one active per carrier+fingerprint).
- **Learning store (`learning.py`):** normalized header fingerprint (SHA-256 of normalized lower
  headers joined with `|`), carrier-scoped active profile lookup/save (new save retires old active),
  toggle enable/disable, alias save/list/find/toggle with scope enforcement, `review needed`
  computed for rows whose source job is `failed`/`rolled_back`.
- **Mapper:** explicit `column_map` (exact normalized source headers, overrides built-ins) and
  transforms `strip_currency` (`$£€,` removed) + `rate_scale` (Decimal multiply, no float).
- **Job runner:** lookup order job mapping → active profile for the trunk's carrier → built-in
  aliases → `needs_input` ("map them on the Mapping tab"); mapped billing cycle read from mapped
  init/increment columns; transforms applied on every reprocess.
- **Mapping tab** (`/jobs/{id}/mapping`, shown for `needs_input` or a job with a saved mapping):
  source sample (first 10 rows), dropdown per template target (required marked), strip-currency and
  rate-scale controls, live HTMX preview fragment (`/partial/mapping-preview`, first 5 converted
  rows), "Remember this mapping for this carrier" checkbox (disabled/refused for carrier-less
  trunks), validation (required targets, unknown columns, positive scale), saves job mapping,
  optionally creates profile, logs `mapping_saved`, re-queues.
- **Learning page** (`/learning`): profiles table (carrier, fingerprint, mapping summary, confirmed,
  source job, active/review needed, enable/disable) and aliases table with scoped "Remember an
  alias" form (carrier or sender-domain; global attempts → 400); toggles CSRF-protected.
- **Audit page** (`/audit`): `job_events` with job/actor/action/UTC date-range filters, newest-first
  server pagination, links to jobs, readable errors on bad dates.
- **Tests (+25: 1113 → 1138):** `test_learning_store`, `test_mapping_runner`, `test_web_d6`;
  `test_db` updated for migration 2.
- **Live VPS (2026-12-15, HTTPS, local-only):** uploaded unknown-header CSV → worker `needs_input` →
  mapping page previewed/mapped with `strip_currency` + `rate_scale` + remember → re-queued →
  `ready_for_review` with converted `0.0012/0.0015` → second identical upload skipped `needs_input`
  via the learned profile → disabled profile on Learning → third upload `needs_input` again →
  re-enabled → audit page showed `mapping_saved` and job filter → test profile/jobs/files removed.

### 2.17 Dashboard D8 — polish and hardening (2026-12-15)

- **Migration `003_review.sql`:** `reviewed_at`/`reviewed_by` on `header_profile` and
  `trunk_alias`; review-needed clears once kept; Learning and failed/rolled-back job pages show
  Keep/Disable prompts (toggle/keep routes accept safe local `next` redirects).
- **Aliases:** marked informational on Learning — no email/sender-domain ingestion exists yet, so
  they do not auto-assign trunks (existing scoped CRUD/CHECK retained).
- **Missed schedules:** `ASSIGN_MAX_LATENESS_HOURS=24`; lateness measured against effective due
  time (`next_attempt_at` or `run_at`); older → assignment `failed` without portal contact,
  linked job `scheduled → uploaded` + `missed_schedule` event + `assignment_missed` notice; limit
  boundary runs; retries unaffected.
- **Backups:** `backup.py` online SQLite backup (single-file DELETE journal, `integrity_check` +
  schema validation, rotation `BACKUP_KEEP=14`), verified restore with pre-restore safety copy,
  WAL/SHM cleanup and atomic replace. CLI `--backup-db`, `--verify-backup PATH`,
  `--restore-db PATH --yes`. `deploy/dumm-e-backup.{service,timer}` added; VPS user timer enabled
  at 03:00 UTC (Persistent) and triggered successfully.
- **Notifications:** `notify.py` supports none/slack/discord/webhook/telegram, never raises,
  redacts secrets; wired to publish failure, daemon processing failure, rejection, final
  assignment failure, rollback success/refusal, missed schedule and worker tick failure.
- **Structured logs:** `worker_log.py` JSONL `logs/worker.jsonl` with `job_id`; daemon tick emits
  job_processed/job_diff/job_publish/command/assignment, run_forever emits tick_failed; `/system`
  shows latest 20 parsed events.
- **Accessibility/mobile:** skip link (verified first Tab stop), main landmark, nav aria-current,
  color-scheme meta, select/textarea focus, 640px/coarse-pointer rules, reduced motion, HTMX
  loading + alert focus. `docs/ACCESSIBILITY_CHECKLIST.md` records manual checklist, 360px no
  overflow, dark mode, screen-reader labels, POST-back behavior, worker-down banner, page-weight
  budget (HTML 3.4–13.7 KB ≤100 KB; static 19.6 KB gzip ≤60 KB; server 9–13 ms <150 ms).
- **Screenshots / operator guide:** real captures in `docs/screenshots/` linked from README's
  upload → approve → schedule → rollback operator guide.
- **Tests (+35: 1138 → 1173):** `test_backup`, `test_notify`, `test_missed_schedule`,
  `test_worker_log`, `test_web_d8`, extended `test_learning_store`/`test_db`/`test_dumm_e`.
- **Live VPS (2026-12-15, HTTPS):** migrations `[1,2,3]`; live backup → verify → restore
  round-trip with services stopped (safety copy validated) then restarted; backup timer enabled
  and run; test job produced structured `job_processed`/`job_diff` records with `job_id` and
  System page events; linked 25h-missed assignment failed locally without touching the switch
  (job back to `uploaded`, `missed_schedule` audit, structured assignment log); screenshots
  captured desktop/mobile/dark; page-weight measured; test job, missed rows and files cleaned up.

### 2.18 Final closeout — version 3.0.0 (2026-12-15)

- Version bumped to **3.0.0** (`ui.py`, `dumm_e.py --version`, README banner, stats,
  `CHANGELOG.md`).
- Linux VPS is the production target; Windows handover/verification is skipped for `main`
  (Windows Task Scheduler/tray scripts remain optional local desktop helpers).
- Dashboard D0–D8, CLI safety invariants and D8 hardening are complete, deployed, verified live,
  committed, and pushed. Deferred: D7/M7/M9 (email/AI).

### 2.19 Hotfix 3.0.1 — rate-deck diff resilience (2026-12-15)

- **Incident:** uploaded job #15 (Fractel CVDELUXE Canada+Domestic, 234,207 rows, trunk 78,
  active deck #247 with 233,990 rows) could not be approved because every diff failed with
  `429 rate limit exceeded — rates allows 120 requests/min per key`. `PAGE_SIZE=200` needed
  ~1,170 GETs; repeated operator saves/requeues added more pressure.
- **Fix:** `Portal.PAGE_SIZE=500` (portal max); `RATES_MIN_INTERVAL_SECONDS=0.55` pacing
  (~109/min) inside `_paginate`/`get_deck_rows`; active-deck row cache
  (`DIFF_CACHE_SECONDS=300`, evicting expired entries); automatic retry for unavailable diffs
  (`DIFF_RETRY_SECONDS=60`, `DIFF_RETRY_ATTEMPTS=3`, attempts stored in summary, reset on
  requeue); heartbeat refreshed during long paging fetches.
- **Recovered live:** worker restarted, job #15 diff computed against deck #247
  (`new 217`, `increase 233,966`, `decrease 15`, `unchanged 9`, `terms_changed 233,990`,
  `prefix_count 234,207`, `active_prefix_count 233,990`), `approve blockers: []`; worker
  heartbeat OK; `/healthz` 200. Operator still needs to pick deck type, tick the two
  `prefix_length` warnings and click Approve.
- **Tests (+7: 1173 → 1180):** page size/progress pacing, row cache + disabled cache, unavailable
  attempt counts, daemon auto-retry boundaries.
- **Version:** 3.0.1 (`ui.py`, CHANGELOG).

### 2.20 Polish 3.0.2 — persistent diff cache, background diffs, smarter re-queue (2026-12-15)

- **Persistent cache:** `diff_runner` stores compressed active-deck rows per deck in
  `data/diff_cache` (`DIFF_CACHE_DIR`, default 24h `DIFF_CACHE_SECONDS`), validates cached row
  count against the deck's `rate_count` before reuse, evicts expired entries, ignores corrupt
  files and survives worker restarts.
- **Background diffs + progress:** `daemon.DiffDispatcher` runs diffs in one daemon thread with
  progress stored via `jobs.set_diff_progress`/`get_diff_progress` (`settings` key
  `diff_progress:<job>`). `tick(diff_manager=...)` (used by `run_forever`) returns immediately
  for diff work; uploads/commands/activations proceed. Job status panel + Diff tab show
  “Rate diff computing — N active-deck row(s) read”; status polling stays live while computing
  and sends `HX-Refresh` once when finished. Approval blocker reads “Rate diff is still
  computing…”. A diff whose job changed during fetch is discarded (`stale`).
- **Smart re-queue:** Understood save only transitions `ready_for_review → received` when trunk,
  effective date or billing cycle changed; confirmation-only edits keep status/diff and log
  `requeued: false`. Mapping save on a ready job skips re-queue when the map/transforms are
  unchanged (changed mapping still re-queues). Understood button/helper copy updated.
- **Tests (+11: 1180 → 1191):** disk cache persistence/expiry/invalidation/corruption, progress
  callback, stale-diff guard, dispatcher background/progress/non-blocking tick, pending-diff UI
  and status refresh, confirmation-only understood save, unchanged/changed mapping re-queue.
- **Version:** 3.0.2 (`ui.py`, CHANGELOG, README).

### 2.21 Gap closure 3.0.3 — manual diff retry + portal session reuse (2026-12-15)

- **Retry diff:** `POST /jobs/{id}/diff/retry` (CSRF-protected) shown on the Diff tab for
  unavailable/failed diffs; requires `ready_for_review` and converted files, clears diff
  summary/rows/progress, logs `diff_retry`, redirects to the Diff tab. The worker computes the
  diff again without reconverting; terminal states return 409.
- **Portal login throttle:** `Portal.login()` retries `429` with numeric `Retry-After` (capped)
  or bounded exponential backoff (`PORTAL_LOGIN_ATTEMPTS=3`, backoff `2s`, cap `10s`), raises a
  readable “sign-in is throttled” error after the last attempt.
- **Session reuse:** `daemon.PortalSession` keeps one Portal session for the main worker loop and
  one for `DiffDispatcher` in `run_forever`; idle ticks don't log in, 401 triggers re-login, and
  sessions close at shutdown.
- **Tests (+5: 1191 → 1196):** diff-retry route/UI/guard/audit, login 429 retry + Retry-After,
  exhausted-login error/backoff, PortalSession reuse across leases and work ticks.
- **Version:** 3.0.3 (`ui.py`, CHANGELOG, README).

### 2.22 Gap closure 3.0.4 — background conversion + retention + restore guard (2026-12-15)

- **Background conversion:** `daemon.ConversionDispatcher` daemon thread with duplicate guard,
  `job_runner.process_job(progress=...)` reporting converting/validating file position/total,
  progress stored via `jobs.set_job_progress`/`get_job_progress` (`settings` key
  `job_progress:<id>`), shown on the job status panel (“Converting deck — file X of Y”). Ticks
  submit and return; direct tick without manager remains synchronous; `run_forever` closes the
  dispatcher on shutdown.
- **Retention/rotation:** `worker_log` rotates `worker.jsonl` to `.1` at
  `WORKER_LOG_MAX_BYTES` (5MB); `deploy/logrotate-dumm-e` template for systemd logs; pre-restore
  safety copies rotate to `PRE_RESTORE_KEEP` (5); `retention.py` + `--cleanup-archive`
  (dry-run/`--yes`) deletes only old unreferenced archive files (referenced `job_files` never
  touched) and prunes empty directories, `ARCHIVE_RETENTION_DAYS=180`.
- **Restore guard:** `backup.live_writers` detects recent heartbeat (< HEARTBEAT_OK_SECONDS) and
  local web listener; `restore_database`/`--restore-db` refuses unless `--force` (still requires
  `--yes`). Service tests use `WEB_PORT=0` isolation.
- **Tests (+9: 1196 → 1205):** job_runner progress, ConversionDispatcher background/duplicate/
  progress/tick drain, conversion-progress UI, restore heartbeat/web-port/CLI `--force` guard,
  pre-restore rotation, worker.jsonl rotation, retention plan/dry-run/apply + CLI.
- **Version:** 3.0.4 (`ui.py`, CHANGELOG, README).

### 2.23 Resilience 3.0.5 — general 429 retry, cache signature/pre-warm, startup cleanup (2026-12-15)

- **General 429 retries:** `Portal._request` retries `429` on safe methods using numeric
  `Retry-After` (capped) or bounded exponential backoff (`PORTAL_THROTTLE_BACKOFF_SECONDS=2`,
  `PORTAL_THROTTLE_MAX_WAIT_SECONDS=10`, `RETRY_ATTEMPTS=3`); unsafe POSTs untouched; login keeps
  its own config/backoff.
- **Cache hardening + pre-warm:** disk cache v2 stores deck signature (`get_deck` fields incl.
  rate_count/prefix_count/updated_at/name etc) and invalidates on signature change or count
  mismatch; legacy list caches still load. `diff_runner.cache_converted_deck` + `job_publisher`
  pre-warm the new deck id cache from converted CSV rows after upload verification/resume, so
  diffs after activation avoid the paced fetch.
- **Startup cleanup:** `daemon.cleanup_stale_worker_state` clears queued/running progress marks
  (`job_progress:*`, `diff_progress:*`), reclaims running commands immediately, and emits
  `worker_started`; called once from `run_forever`.
- **CI:** workflow already existed (Ubuntu/Windows × Python 3.11/3.13, Ruff + pytest); added
  manual `workflow_dispatch` and 15-minute job timeout.
- **Tests (+7: 1205 → 1212):** 429 retry/backoff + unsafe POST untouched, cache-converted
  pre-warm, signature invalidation, publisher cache warm assertion, startup cleanup and
  run_forever cleanup.
- **Version:** 3.0.5 (`ui.py`, CHANGELOG, README).

### 2.24 Deck retention + timing telemetry 3.1.0 (2026-12-16)

- **Switch deck retention (`--prune-decks`, dry-run; `--yes` deletes):** only decks in the
  Dumm-E-created ledger (`deck_responses.jsonl` + job fallback) are candidates; keeps currently
  assigned decks (`rate_deck_id`/`inbound_rate_deck_id`), decks of pending/running assignments
  and non-terminal jobs, plus newest `DECK_KEEP_PER_TRUNK=4` Dumm-E decks per trunk. Unmapped or
  ambiguous decks are skipped; live assignments rechecked right before each delete; per-deck
  errors reported. Deck response records now include `trunk_id`/`trunk_name`.
- **Local archive deck retention:** same command also prunes local archive files for older
  unprotected jobs per trunk (keep newest 4 + non-terminal), removes their `job_files` rows and
  adds a `files_pruned` audit event; files outside `ARCHIVE_DIR` are never touched.
- **Timing telemetry (`timing.py`):** JSONL timings for portal requests (normalized endpoints),
  job conversion stages, diff stages, publish upload/verify, dispatcher queue waits and active
  worker ticks; rotation at 5 MB; top-10 summary on `/system` and `--timing-report` CLI.
  `docs/PERFORMANCE.md` records baseline measurements + optimization guidance. `TIMING_ENABLED`,
  `TIMING_LOG`, `TIMING_LOG_MAX_BYTES`.
- **Tests (+10: 1212 → 1222):** deck retention plan/apply/safety refusal + unmapped skip; local
  archive pruning protection; timing record/summarize/disable/rotate/portal/CLI/System summary.
- **Version:** 3.1.0 (`ui.py`, CHANGELOG, README, docs/PERFORMANCE.md).

### 2.25 Export-first active-deck fetch 3.1.1 (2026-12-16)

- **Speedup:** `Portal.get_deck_rows` first calls the switch's async CSV export
  (`POST rate-decks/{id}/rates/export?search=` → poll `GET jobs/{id}` → download
  `GET jobs/{id}/file`), parses the exported CSV headers (`Prefix`, `Inter Rate`, …) into the
  same 8-field row dicts, reports progress every 10k rows, and falls back to the paced 500-row
  pagination if export fails or the CSV is unusable. Replaces ~468 requests / ~3.5 min for a
  234k-row active deck with one export job + download.
- **Config:** `RATES_EXPORT_ENABLED=1`, `RATES_EXPORT_POLL_SECONDS=0.5`,
  `RATES_EXPORT_TIMEOUT_SECONDS=180`.
- **Tests (+2: 1222 → 1224):** export POST/poll/file path + parsed rows/progress; export failure
  falls back to paginated rows.
- **Version:** 3.1.1 (`ui.py`, CHANGELOG, README, docs/PERFORMANCE.md).

### 2.26 UI smoothing 3.1.2 (2026-12-16)

- **Queue:** `jobs.queue_jobs(sort=...)` supports `newest` (default, chronological
  created_at/id desc), `oldest`, `attention`; `/queue` Sort selector persists sort in base query
  and HTMX rows partial.
- **Locked forms / notices:** Understood and Mapping edit forms render only for editable statuses
  (received/needs_input/ready_for_review/failed), with locked notices otherwise; all action
  redirects include a notice banner (`?notice=...`) and preserve submitted values/checks on 400.
  Approve blocker panel includes a next-step link to Understood/Diff.
- **Live refresh (historical; superseded in 3.2.0/3.3.0):** this release used
  `HX-Refresh`; current behavior uses minimal polling, OOB next-task updates, and `taskContentChanged`
  reloads only when idle.
- **JS/CSS:** global submit guard disables submit controls (`Working...`, `aria-busy`) and blocks
  duplicate submits, resets on pageshow/htmx errors; alerts scroll into view/focus; `.notice` and
  disabled-button styles.
- **Tests (+6: 1224 → 1230):** queue sort modes, non-editable form locking, understood
  notice/preserved invalid values, page_status refresh, approve preserved choices, schedule
  preserved date/time; JS/CSS guard assertions.
- **Version:** 3.1.2 (`ui.py`, CHANGELOG, README).

### 2.27 Loading/background activity indicators 3.1.3 (2026-12-16)

- **Global top progress bar:** `base.html` `#top-progress` + `#global-status`; `app.js`
  `startProgress`/`stopProgress` on form submits and user-initiated HTMX requests, skipping
  `[data-bg-poll]` background polls; CSS top-progress/sr-only/dot-spin/progress styles and
  reduced-motion compatibility.
- **Live worker activity pill:** `health.background_activity()` aggregates running/queued
  conversion and diff progress, commands, received/approved job counts and heartbeat state;
  `webapp/deps.py` adds activity to every render; `/partial/activity` returns `_activity.html`
  (3s poll, spinner dot, busy/idle/Worker down); base header includes it.
- **Job/queue progress visuals:** `_status.html` uses native `<progress>` for conversion
  (value/max) and diff (indeterminate); `_macros.next_action` shows Processing…/Publishing…;
  approve blockers link to Diff; `_status.html` and queue rows marked `data-bg-poll`.
- **Tests (+5: 1230 → 1235):** `test_activity.py` (labels for conversion/diff/command/received/
  approved/idle/down, auth-protected partial, page loading markup/progress); JS/CSS assertions.
- **Version:** 3.1.3 (`ui.py`, CHANGELOG, README).

### 2.28 Dashboard responsiveness and page order 3.2.0 (2026-12-16)

- **DB connection fixes:** `db.connect` sets `busy_timeout` first, skips redundant WAL mode sets,
  and runs migration once per DB path/inode per process; `assignments.connect` likewise initialises
  schema/WAL once per path. Regression tests in `test_db.py`.
- **Health/render:** `webapp/deps.py` derives worker context from one `background_activity()` call;
  `/partial/activity` no longer computes activity twice.
- **Polling:** `_status_context` minimal queries; stable statuses have no `hx-get`/`hx-trigger`;
  status changes/diff finish return OOB swaps (now `#next-task` and `#job-status-badge` in 3.3.0)
  with no `HX-Refresh`. Old action partials were removed in 3.3.0 in favor of dedicated task pages.
- **Typing protection:** `app.js` `canPoll` (hidden tab, editable focus, dirty forms) + dirty
  tracking; poll triggers use `[canPoll()]`; mapping/schedule previews marked `data-quiet-request`.
- **Page order:** job page header/alerts → progress → action card → tabs/content → details
  `<details>`; ready edit form collapsed; System page Timing summary last.
- **Tests (+5: 1235 → 1240):** DB init-once tests, polling/OOB tests, page-order test, system order.
- **Version:** 3.2.0 (`ui.py`, CHANGELOG, README).

### 2.29 Input-first gate and dedicated task pages 3.3.0 (2026-12-16)

- **Draft gate:** migration 004 adds `processed_inputs_hash`; new `draft` status; upload collects
  trunk/date/cycle/files and creates draft; worker ignores drafts. Saves never requeue.
- **Explicit process/reprocess:** `POST /jobs/{id}/process`; hash comparison marks stale inputs;
  approval blocked in UI/backend until Reprocess; daemon skips stale auto-diff.
- **Task pages:** dedicated Inputs, Review, Schedule and Rollback pages; job shell shows Next task
  only; blocked Review hides Approve form/warnings/deck controls; queue deep-links to task pages.
- **Tests (+9: 1240 → 1249):** `tests/test_input_gate.py` + updated approval/mapping/schedule tests.
- **Version:** 3.3.0 (`ui.py`, CHANGELOG, README).

### 2.30 Review follow-ups 3.3.1 (2026-12-16)

- **Retention:** `draft` added to protected statuses in `retention.py` and `deck_retention.py`.
- **ZIP uploads:** upload whitelist now includes `.zip`; single-file ZIP converts, multi-file ZIP
  stops as `needs_input` safely.
- **Task refresh:** status poll includes `tab`; changes on task tabs send `HX-Trigger:
  taskContentChanged` and JS reloads only when `canPoll()`; Schedule page has Refresh status link;
  schedule POST redirects to `/schedule`.
- **Draft discard:** CSRF-protected confirmation POST `/jobs/{id}/discard` removes draft DB rows
  and unreferenced archive files only.
- **Tests (+6: 1249 → 1255).** Docs synced; version 3.3.1.

### 2.31 Portal contract probe and route split 3.4.0 (2026-12-16)

- `portal_contract.py` + `--check-portal` / `--check-portal-export` read-only probe; tests in
  `test_portal_contract.py`; route tests updated to patch `job_pages.DIFF_PAGE_SIZE`.
- `webapp/routes/jobs.py` split into `job_context.py` (shared helpers), `job_pages.py` (GETs and
  partials), `job_actions.py` (POST actions), with `jobs.py` as router facade.
- **Tests (+7: 1255 → 1262).** Docs synced; version 3.4.0.

### 2.32 ZIP extraction and dashboard merge 3.5.0 (2026-12-16)

- Recursive ZIP extraction (`uploads.extract_archive`) expands all CSV/XLSX members across nested
  folders/multiple ZIPs with safe size/empty checks; non-deck hidden/macOS entries skipped.
- Migration 005 adds `jobs.merge_files`; upload/Inputs merge checkbox; `job_runner` merges frames
  into one converted deck when enabled, or converts each source separately.
- **Tests (+3: 1262 → 1265):** nested multi-ZIP extraction + merged conversion, separate conversion,
  empty-ZIP rejection, merge input-hash; migration count 5.

### 2.33 Security and data-safety hardening 3.6.0 (2026-12-18)

- **Login throttle identity:** `webapp/routes/auth.py` prefers `X-Real-IP` and then the right-most
  `X-Forwarded-For` entry (nginx's appended peer), never the client-supplied first entry.
- **Fail-closed session secret:** `webapp/app.py` raises on a blank `WEB_SECRET_KEY` instead of
  using a known development fallback.
- **Partial-resume publish guard:** resuming an existing deck with a non-empty rate count that
  differs from the converted rows (or cannot be read) moves the job to `needs_input` without
  uploading, so a retry cannot duplicate live rows. An empty deck still resumes normally.
- **Single-instance worker lock:** `worker_lock.py` + `config.WORKER_LOCK` (`data/worker.lock`);
  `daemon.run_forever` exits 2 when another worker holds the lock.
- **Observability & cleanup:** export-to-pagination fallback records `export_deck_rows_fallback`
  timing with its error; failed upload-job creation removes unreferenced archive files.
- **Tooling/docs:** exact dependency pins (numpy pinned per Python version), CI adds Python 3.14,
  ruff checks `F` (unused imports/variables/f-string mistakes), docs synced, version 3.6.0.
- **Tests (+39: 1265 → 1304):** new `test_worker_lock.py`, `test_csvsafe.py`, `test_approvals.py`,
  `test_panel.py`, `test_scheduling.py`; security, partial-resume, second-worker, fallback and
  upload-cleanup regressions added across existing suites.

### 2.34 Dashboard UI refresh and global learning 3.7.0 (2026-12-18)

- **Topbar/nav:** styled logout account button; Queue → **Dashboard** (`/dashboard`, `/queue`
  alias retained), Upload → **Upload a Deck**, Jobs → **Rate Activation Tasks**.
- **Workflow breadcrumb:** `Dashboard › Task #N › Inputs › Mapping › Review › Schedule`, each step
  always visible with its own page (locked explanation when not applicable); removed the 10-step
  progress pills; Preview/Diff/Files/History are secondary reference tabs.
- **Upload prefills:** billing cycle defaults to `12/6` and updates on trunk choice from
  `trunks.default_billing_cycle` (populated from the active deck's `billing_cycle` during
  `directory.sync_trunks`); filename date hints via `dates.date_from_filename` stored with
  `filename_hint` provenance. A differing/unparseable date in the file stops processing as
  `needs_input` until confirmed on Inputs; saving Inputs records `operator`.
- **Delete/discard:** local-only delete for `draft`, `needs_input`, `ready_for_review`, `failed`
  and `rolled_back` via dashboard Actions, `/jobs/{id}/delete` confirmation page and the Inputs
  card; blocked for `received`/`approved`/`uploaded`/`scheduled`/`active` and active work. Never
  touches switch decks; deletes unreferenced archive files and cleans events/findings/diff rows.
  Per-source-file **Remove file** on Inputs for editable tasks.
- **Global learning:** migration `006_global_learning.sql` adds `global_column_alias` (backfilled
  from active profiles) and `jobs.effective_date_source`. Remembered column names are global
  across all trunks/carriers (lookup: job map → carrier profile with transforms → global
  profile/aliases column-map only → built-in aliases); transforms stay carrier-scoped. Remember
  now works for carrier-less trunks; Learning page lists/toggles/keeps global aliases.
- **Tests (+28: 1304 → 1332):** `test_directory.py`; filename parser, mismatch/provenance,
  upload prefill, delete/remove-file, breadcrumb/nav and cross-carrier global learning tests.

### 2.35 Security/web logging and admin audit 3.8.0 (2026-12-18)

- **Web/security log:** `web_log.py` + `logs/web.jsonl` (self-rotating at `WEB_LOG_MAX_BYTES`)
  via `RequestLogMiddleware`: login success/failure/throttle/logout, CSRF rejection, mutation
  requests and every 4xx/5xx response with `request_id`, actor, trusted IP, path, status and
  latency; unhandled 500s log a redacted, bounded traceback and error pages/headers carry the same
  `X-Request-ID`. Secrets are scrubbed from messages/tracebacks.
- **Admin audit:** `admin_audit.py` + `data/admin_audit.jsonl` records task deletion (survives
  `job_events` removal), source-file removal, mapping remembers and all learning profile/alias
  create/toggle/keep mutations.
- **Permissions/rotation/docs:** `config.append_jsonl` forces JSONL files to `0600`; example
  logrotate template points at `/root/Dumm-E`; `.env.example` documents `WEB_LOG`,
  `WEB_LOG_MAX_BYTES`, `ADMIN_AUDIT`.
- **Tests (+15: 1332 → 1347):** `test_web_log.py`, `test_admin_audit.py`, `test_web_hardening.py`.

### 2.36 Immediate activation, safe rollback deck deletion and horizontal breadcrumb 3.9.0 (2026-12-18)

- **Breadcrumb:** locked to one horizontal scrollable row (`flex-direction: row`,
  `flex-wrap: nowrap`) and static CSS/JS links check-busted with `?v=<APP_VERSION>`.
- **Approve & publish + activate immediately:** Review has a second approval action; worker runs
  create → upload → verify → schedule due now → activate → read-back in one step, reusing the
  assignment/previous-deck/rollback machinery. Uploaded rows have the `effective_date` header but
  blank values; the job effective date is retained for the deck name. Blocked if another activation
  is pending/running on the trunk. Migration `007_immediate_activation.sql` adds `jobs.activate_now`.
- **Rollback deck deletion:** after restore + read-back, deletes the rolled-back deck only when
  `operations.owns_deck` proves Dumm-E created it and no trunk outbound/inbound still references it;
  otherwise keeps it with `deck_delete_skipped`/`deck_delete_error`. Results are written to
  assignment audit, job event, notification, CLI output and rolled-back task note.
- **Tests (+11: 1347 → 1358):** immediate approval/blanking/pending block, rollback deck-deletion
  safety cases, operations ownership, breadcrumb CSS/cache-bust assertions.

### 2.37 Discard uploaded/scheduled tasks 3.10.0 (2026-12-18)

- **UI:** Discard task action on task header, Inputs page and Schedule page for `uploaded` /
  `scheduled` tasks; `/jobs/{id}/delete` shows discard confirmation and `/discard` queues a
  `discard_task` worker command, cancelling pending activation schedules first. A pending command
  shows "Discard requested — waiting for the worker" and hides the action; duplicate requests
  redirect cleanly.
- **Worker:** `daemon._discard_task` validates status, cancels any pending assignment, deletes the
  unactivated deck via the same ownership/reference safety helper used by rollback, then deletes
  local rows (`jobs.delete_job_rows`) and unreferenced archive files
  (`uploads.cleanup_archived_files`). Switch delete failure keeps the task with a `discard_failed`
  event and `task_discard_failed` notification for retry; skipped deck deletion proceeds with
  `task_discard_warning`; admin audit records `task_discard_requested` and `task_discarded`.
- **Tests (+4: 1358 → 1362):** uploaded/scheduled discard UI/queueing/pending state, worker
  deletion/cleanup, and switch-delete failure handling.

### 2.38 Ops reliability, audit visibility and workflow safety 3.11.0 (2026-12-18)

- **Deploy/ops:** `deploy.sh` restarts web + worker, waits for `/healthz`, runs `--status`;
  `deploy/` units use `/root/Dumm-E` + `UMask=0077`, worker unit added, nginx template has HSTS.
- **Audit/security UI:** `/audit?view=admin` filterable/paginated admin audit with CSV export
  (`/audit/admin.csv`); `/system` shows latest 20 `web_log` events; error page links Dashboard;
  `admin_audit.jsonl` rotates at `ADMIN_AUDIT_MAX_BYTES`.
- **Filename-hint safety:** a `filename_hint` date with no file date column adds a
  `filename_date_unconfirmed` warning requiring acknowledgement on Review or correction on Inputs.
- **Discard polling:** uploaded/scheduled pages poll while `discard_task` is pending; when the
  worker deletes the task, the status partial returns `HX-Redirect` to `/dashboard?notice=task_discarded`.
- **Tests (+8: 1362 → 1370):** admin audit rotation/view/export, system security events, filename
  hint warning/no-warning cases, discard polling/redirect, deploy asset checks.

### 2.39 Discard failure UX, deck-ownership ledger, audit/backup durability 3.12.0 (2026-12-18)

- **Discard failure UX:** parser/page context surfaces latest `discard_failed` error on Inputs/
  Schedule/next-task; pending discard poll includes `discard=1` and `job_status_partial` returns
  `HX-Refresh: true` when the command ends without deleting the task, showing the retryable action.
- **Deck ownership ledger:** migration `008_deck_ownership.sql` adds `owned_decks`;
  `deck_ownership.py` records decks created/resumed by CLI and dashboard publish, checks DB then
  operations-log fallback, backfills old intent records (worker startup calls
  `backfill_from_operations`), and forgets deleted decks; rollback/discard use it.
- **Audit durability:** `admin_audit.records(include_rotated=True)` includes `.1`; new
  `/audit?view=security` view and `/audit/security.csv` expose filtered searchable `web_log`
  history including `.1`; `/system` links to all three audit views.
- **Backup verification:** `backup.latest_backup()` + `--verify-latest-backup`; backup/verify
  failures notify `backup_failed`; deploy backup service runs backup then verify with
  `/root/Dumm-E`, `UMask=0077`, backup.log redirection; README paths updated.
- **Tests (+10: 1370 → 1380):** ownership ledger/backfill, discard failure refresh/UI, security
  audit view/CSV, backup verify/notifications, rotated audit, backup deploy template.

### 2.40 Self-test, retention ledger integration and backup durability 3.13.0 (2026-12-18)

- **`--self-test`:** `self_test.py` refuses any trunk except exactly `BTCL TNT TRUNK`; scratch
  deck create → upload/verify 2 rows → activate/read-back → restore previous/read-back → delete;
  failure cleanup restores/deletes where safe and reports any kept deck; `dumm_e._self_test`
  prints steps and returns 2 on failure.
- **Retention:** `deck_retention.load_created_decks` merges `owned_decks`; applied deletions call
  `deck_ownership.forget`.
- **Audit-artifact backups:** `backup.backup_audit_files` archives JSONL audit/operations files
  and rotated segments to `dumm_e-audit-*.tar.gz` (0600, rotated); `--backup-db` writes it and
  prints the path.
- **Multi-segment log rotation:** `WEB_LOG_ROTATIONS` / `ADMIN_AUDIT_ROTATIONS` (default 3);
  `records()`/`tail()` include all numbered segments.
- **Tests (+11: 1380 → 1391):** self-test happy/refusal/failure cleanup/CLI, retention ledger
  ownership, audit archive backup/CLI, multi-segment admin audit rotation.

## 3. What is left

### 3.1 Known gaps, in priority order

| # | Gap | Impact | Effort |
|---|---|---|---|
| 1 | ~~systemd path unverified on a real host~~ | **Done (2026-12-15).** On the production VPS: linger on, timer installed/enabled, service ran (exit 0, `ran nothing due`), `--test-worker` exit 0. Fixed the session-lock gate to be Windows-only | — |
| 2 | ~~`_deck_records()` re-reads the whole JSONL per repaint~~ | **Done.** The unused per-repaint count was removed; Deck History still reads the log when you open it, which is the right time | — |
| 3 | ~~`UnknownLayout` messages read like developer prose~~ | **Done.** The message now names the expected Prefix / Inter / Intra columns and what to check | — |
| 4 | ~~"Choose files from another folder…" still asks you to type a path~~ | **Done.** Opens a native `tkinter` file dialog where a desktop is available; otherwise falls back to the typed path | — |
| 5 | ~~What's Live shows only the last 10 decks~~ | **Done.** Deck History now lists every saved deck (oldest first) with a count | — |
| 6 | ~~Rate diff not yet run against the live switch~~ | **Done (2026-12-14).** Read-only against **BTCL TNT TRUNK**: `get_deck_rows` fetched all 29,479 rows of active deck #250 in ~43 s (money as strings); the BLC diff and `delta_as_full` warning rendered correctly | — |

### 3.2 Findings from the live logs (2026-12-09)

Reading `logs/scheduler.log`, `data/assignments.jsonl` and the Task Scheduler state turned up four
things worth recording.

**1. The worker silently stopped for six hours.** 05:00 → 11:00 with no runs, then
`Last Result: -2147020576` (`0x800710E0`, "refused"). The task is registered **interactive only**,
and the machine rebooted at 12:12 — an interactive-only task will not start when nobody is logged
in. This is the exact failure `--test-worker` warns about, and it now explains itself in the health
message instead of printing a signed integer.

**2. Deck 243 was queued twice**, 30 minutes apart (rows 9 and 10). The second run was a no-op
("already assigned"), so the outcome was harmless, but a duplicate schedule path is worth watching.

**3. The old application's data was still on disk.** `dummy.log` (375 lines), `dummy.db`,
`jobs.jsonl`, `audit.jsonl`, `trunks.csv`, `.portal-write.lock`, `snapshots/` — from the previous
design that had an email reader and an LLM orchestrator, both of which this spec explicitly rules
out. None is referenced by any module, test or doc. **Deleted.**

**4. `data/archive/` holds 430 MB of real carrier decks** (287 files, Nov 4–21), including the
original BTCL, BLC, Convo, Dial World and Fractel files plus saved `message.eml` sources. This is
**kept deliberately** — it is historical carrier data, not application state, and deleting it is not
reversible. It stays in `data/archive/`; `data/` is git-ignored, so it is never committed.

### 3.3 Deliberately not done

- **`.xls` support** — dropped rather than adding `xlrd`. Every carrier sample is CSV/XLSX/ZIP.
- **An LLM fallback** for ambiguous layouts. The spec says stop and ask a human; a wrong guess
  creates a live billing deck. (D7/M9 email/AI stays deferred.)
- **Windows handover verification** — skipped for `main`: the production deployment target is the
  Linux VPS; Windows Task Scheduler/tray scripts remain for optional local desktop use.
  (A web dashboard was later added through `DASHBOARD_PLAN` D0–D8; the original lean CLI remains.)

### 3.3 Spec questions — answered

1. **Is the portal restricted by IP?** **No** (owner, 2026-12-09). A VPS worker is not blocked by
   an IP allowlist.
2. **If the file's date and `--effective-date` disagree, which wins?** The flag wins only after an
   explicit confirmation; rejecting it aborts. Headless runs cannot confirm, so they stop with a
   clear error. Mixed dates in one file/merge stop and ask, or require `--effective-date`.

---

## 4. What we could do next

Most earlier ideas are now done: per-trunk billing cycle, `--dry-run`, rate diff against the live
deck, past-date warning, run-log CSV export, notifications, `--status --json`, archive/deck
retention commands, export-first active-deck fetch, and (3.6.0) the dashboard security,
partial-resume, worker-lock, dependency-pinning and lint hardening. Remaining ideas:

- **A `--self-test` that runs end to end** against a scratch deck name and rolls itself back, so a
  new deployment can be proven without touching BTCL.
- **A concurrency guard between interactive CLI runs for the same trunk** (worker commands and the
  queue are safe; two humans converting for one trunk at the same time are not).
- **Coverage reporting in CI** (`pytest-cov`, soft threshold) and optionally widening lint beyond
  Pyflakes `F` (e.g. a small bugbear/`B` subset).
- **Split `dumm_e.py`'s subcommand handlers** (backup/retention/status/portal-check) into a small
  `cli_commands.py`, leaving the entry point argument parsing + wiring.
- **Colour-blind check**: status already pairs a glyph and a word with colour, so this is a review,
  not a change.
- **A `--no-color` documented example** in the README for piping into a file.

### 4.1 Explicitly not recommended

- **Auto-assigning on upload.** The spec requires a separate step, and the two-stage design is what
  makes rollback meaningful.
- **Guessing an unknown layout.** Ask, or add an alias deliberately.
- **Adding a dependency for the UI.** The hand-rolled presentation is why the app runs anywhere
  Python does.

---

## 5. How to verify the current state

```powershell
python -m pytest -q                  # 1391 passed
python dumm_e.py --version           # Dumm-E CLI 3.13.0
python dumm_e.py --test-worker       # read-only health probe
python dumm_e.py --list-assignments  # the queue as it stands
python dumm_e.py --backup-db         # verified SQLite snapshot in data/backups/
```

On the server, after `./install.sh`:

```bash
./run.sh --test-worker
systemctl --user status dumm-e-worker dumm-e-web dumm-e-backup.timer
journalctl --user -u dumm-e-worker -f
tail -f logs/worker.log              # one timestamped line per run
tail -f logs/worker.jsonl            # structured events with job_id
```

---

## 6. Document map

| File | Purpose |
|---|---|
| `AGENTS.md` | The product spec and hard rules. **Read before changing behaviour.** |
| `ARCHITECTURE.md` | Module responsibilities and data flow. |
| `README.md` | Operator-facing: install, use, safety guarantees. |
| `IMPLEMENTATION_STATUS.md` | This file: what is built, what is left, what could come next. |
| `docs/Learnings.md` | Portal API facts gathered empirically. |

