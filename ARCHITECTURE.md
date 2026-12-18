# Dumm-E CLI architecture

A small, offline-first converter with a thin terminal front-end. One job: turn carrier rate decks
into the SBC template and upload them to the switch. Each module is small enough to read in one
sitting and has its own test file.

```
                     ┌──────────── dumm_e.py (CLI) ─────────────┐
                     │  parse args · wire the pieces · exit code │
                     └───┬───────┬───────┬───────┬───────┬──────┘
                         │       │       │       │       │
                   inputs.py  trunks.py  │   report.py  publish.py
                    resolve    choose    │    run log    create+upload
                         │       │       │       │           │
                         │       │  pipeline.py  │           │
                         │       │  convert_files│           │
                         │       │       │       │           │
                         │       │  ┌────┴────┐  │      (portal.py)
                         │       │  │cleaner  │  │
                         │       │  │mapper   │  │
                         │       │  │validator│  │
                         │       │  └─────────┘  │
                         └───────┴───────────────┴───────────┘
                            domain.py · dates.py · prompting.py
                            config.py  (shared vocabulary & defaults)

                     ui.py — every module above prints through this one
```

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | `.env` credentials, paths (`inbox/`, `inbox/converted/`, `data/deck_responses.jsonl`), conversion defaults (12/6, ISO dates, country code). |
| `ui.py` | The only module that decides how things look. One shared box width (`PANEL_WIDTH`, clamped to the terminal) so the banner, Status and Options line up: `box_top` / `box_row` / `box_bottom` / `boxed`, `split_content` for a left/right row, `highlight` for the full-width selection bar, and `badge` (`[OK]` / `[WARN]` / `[FAIL]`, always a word plus colour). `clear()` + `pause()` repaint the panel per refresh while keeping output readable — both are no-ops without a live TTY, so piped logs never receive `\033[2J` and a piped `--menu` never blocks. Plus the wordmark banner, accent-bar headings, aligned fields, `table()`, status glyphs, `clip_visible` (ANSI-aware trim so a row never bursts a box), ASCII fallback, colour, and the spinner. |
| `dates.py` | Carrier date parsing (`DATE_FORMATS`, `to_date`, `to_iso`, `format_carrier_date`) plus the clock-time helpers the assignment prompt needs: `require_time` (`22:00` / `10:00 PM`), `to_local_instant` (local pick → the queue's UTC instant, converted exactly once), `display_local` (renders both a stored UTC instant and schtasks' naive local time without double-shifting), `display_utc`, `utc_midnight`. |
| `cleaner.py` | `read_clean(path, pick=...)` → DataFrame of strings. Handles zip, xlsx, UTF-8 BOM, UTF-16, `cp1252`, `#` comment lines (including a header written as a `#` line), blank `,,,` rows, Excel numeric cells (`1201200.0` → `1201200`). Rejects rows with extra non-empty fields. **Ambiguity is settled, not guessed:** several CSVs in a zip or several sheets in a workbook go through the `pick` callback (the human, via the same picker as the trunk menu); with no callback it raises `UnknownLayout` naming every candidate. A single candidate never prompts. Legacy `.xls` is deliberately **not** accepted: it needs `xlrd`, which is not a dependency, so it is refused at the door with a clear message instead of failing inside pandas. |
| `mapper.py` | Alias table → template. `to_template` is a thin assembly of `_indeterminate_max`, `_default_when_blank`, `_format_dates` and `normalize_prefix` (bare 6-digit NPANXX get `1` prepended). Rates stay exact text; `Decimal` is only used to compare. |
| `validator.py` | `validate` runs one `_check_*` function per rule and collects `Issue`s: `_check_shape` (header, required columns, empty deck — fatal, so it short-circuits), then prefixes, rates, high-rate, int fields, connect fee, grace time, formula injection and effective date. Errors block upload; warnings are reported. 17 issue codes (12 errors, 5 warnings). |
| `domain.py` | The vocabulary the rest shares: `Conversion`, `UnknownLayout`, `MissingInput`, `build_deck_name`, `parse_billing_cycle`, `needs_billing_cycle`. No I/O. |
| `diff.py` | `compare_files` / `delta_warning` — the rate diff between the converted CSV(s) and the deck currently assigned to the trunk (PROJECT_PLAN I4). Counts new/removed/changed prefixes and up/down rate cells, keeps the largest moves as `Decimal`, and warns (`delta_as_full`) when the new deck covers less than `PREFIX_COUNT_FULL_WARN` of the active one. Pure and offline; the caller supplies the active rows. |
| `operations.py` | Append-only intent log (`data/operations.jsonl`). A `pending` `create_deck` line written before the create call, and read back by `publish`, is what stops a crashed run from creating a second deck (PROJECT_PLAN I5). |
| `db.py` | Dashboard SQLite store: connects to the shared `data/dumm_e.db` (WAL, FK on, busy_timeout first), applies numbered `migrations/*.sql` tracked in `schema_migrations` once per DB file per process, coexists with `assignments.py`'s PRAGMA user_version. |
| `jobs.py` | Job state machine: `ALLOWED_TRANSITIONS` table (including `draft`), `create_job`, `transition` (transactional update + `job_events` audit row), `inputs_hash`/`reprocess_needed`, files and event helpers. |
| `commands.py` | Web→worker command queue (`pending`→`running`→`done`/`failed`): atomic `claim_next`, `finish`, `reclaim_stale`. |
| `health.py` | Worker heartbeat in `settings` (`write_heartbeat`/`heartbeat`), `worker_state` thresholds (ok <120 s, warn <300 s, fail), `background_activity` for the header activity pill (also supplies worker badge state in one query), `system_info` for the System page. |
| `daemon.py` | Continuous worker loop (`tick`, `run_forever`): heartbeat, received jobs (`job_runner`, background `ConversionDispatcher` with `job_progress`), rate diffs (`diff_runner`, background `DiffDispatcher` thread with `diff_progress`), approved jobs (`job_publisher`), due assignments via `worker.run_due`, command execution (`sync_trunks`, `rollback`), persistent `PortalSession` reuse (main loop + diff thread). |
| `retention.py` | Conservative archive cleanup: plans/deletes old unreferenced files and older per-trunk local deck jobs under `ARCHIVE_DIR` (protected statuses + newest N kept), prunes empty dirs. |
| `deck_retention.py` | Dumm-E-owned switch deck retention: ledger + job ownership mapping, assigned/scheduled/protected rules, newest N per trunk, dry-run plan and guarded apply. |
| `timing.py` | JSONL timing telemetry (size-rotated) + `timed()` context manager + `summarize()` for `/system` and `--timing-report`. |
| `diff_runner.py` | Rate diff vs active deck (portal export-first fetch with paced 500-row fallback), gzip disk row cache (`data/diff_cache`, 24h, metadata-signature + rate-count validated), converted-deck cache pre-warm, progress callbacks, stale-result guard. |
| `directory.py` | `sync_trunks(portal)` upserts carriers/trunks into the DB and records each trunk's active-deck `billing_cycle` as a local prefill hint; `list_trunks` reads them. |
| `uploads.py` | Web upload staging/validation/archiving: CSV/XLSX whitelist, streaming SHA-256 with size cap, `ARCHIVE_DIR/<yyyy>/<mm>/<sha16>_<safe-name>`, duplicate lookup on non-failed jobs. |
| `job_runner.py` | Worker-side processing of `received` jobs: read/convert/validate original files with the CLI modules, resolve date/cycle, write converted CSV(s) to archive, store findings + provenance in the DB, transition to `ready_for_review`/`needs_input`. Consults job mapping → active carrier-scoped header profile (with transforms) → global learned profile/column aliases (column map only, transforms ignored) → built-in aliases; a `filename_hint` date that disagrees with the file's date raises `NeedsInput`. |
| `learning.py` | Learned mappings (D6): normalized header fingerprint, carrier-scoped `header_profile` (keeps transforms), global `global_column_alias` shared across all trunks/carriers (column names only), global profile reuse across carriers, scoped `trunk_alias` save/find/toggle/list (never global), and "review needed" flags for failed/rolled-back source jobs. |
| `deck_ownership.py` | Durable SQLite ledger (`owned_decks`) of switch decks created/resumed by Dumm-E, with operations-log fallback and startup backfill; rollback/discard/retention check it before deleting and forget deleted decks. |
| `self_test.py` | `--self-test`: scratch deck create → upload/verify → activate/read-back → restore previous/read-back → delete, restricted to exactly one `BTCL TNT TRUNK`; cleanup restores the trunk and deletes the deck where safe. |
| `migrations/002_learning.sql` | Adds job mapping columns, `trunk_alias` (scope CHECK) and `header_profile` (partial unique active index). |
| `migrations/003_review.sql` | Adds `reviewed_at`/`reviewed_by` to `header_profile` and `trunk_alias` for the keep/disable review prompt. |
| `backup.py` | SQLite online backup (single-file snapshot, integrity+schema validation, rotation), verified restore with pre-restore safety-copy rotation, live writer/web-port guard (`--force` override), and sidecar cleanup. |
| `notify.py` | Best-effort failure/rollback notifications for Slack, Discord, generic webhook and Telegram; redacts secrets from errors. |
| `worker_log.py` | Structured JSONL worker event log (`logs/worker.jsonl`) with `job_id`, size-based rotation to `.1`, plus `tail()` used by `/system`. |
| `web_log.py` | Structured web/security JSONL (`logs/web.jsonl`, rotate to `.1`): request-metadata helpers, secret redaction, bounded traceback formatting, login/CSRF/mutation/error events keyed by `request_id`. |
| `admin_audit.py` | Append-only admin audit JSONL (`data/admin_audit.jsonl`): task deletions, source-file removal and learning-profile/alias mutations that must survive row deletion. |
| `approvals.py` | Approval checklist shared by the Approve panel and POST handler (errors, warnings, deck type, billing confirmation, readable diff, Full-vs-Delta acknowledgement, date/trunk, converted rows) and deck-name helper. |
| `job_publisher.py` | Worker-side publishing of `approved` jobs: job-scoped create-deck intent, reuse/collision/name checks, `lrn_billing=True`, upload converted CSV(s), verify imported + switch deck row counts, pre-warm new-deck diff cache, resume-safe; transitions to `uploaded`/`needs_input`/`failed` with audit. For `activate_now` jobs it blanks every uploaded row's `effective_date` value (header and deck-name date kept) and immediately schedules/activates the deck through the assignment worker. |
| `preview.py` | Streamed CSV paging (`read_page`) with an optional total hint so large decks are never loaded whole. |
| `csvsafe.py` | Shared formula-injection guard (`safe_cell`, `sanitize_csv_text`) used by exports, file downloads and `diff.csv`. |
| `webapp/` | FastAPI dashboard shell: `app.py` (middleware order security→session→request-log→auth, request IDs, error pages, Jinja `utc`/`bytesize` filters), `security.py` (scrypt, throttle, CSRF, CSP), `deps.py` (CSRF dependency + rejection log, template render), routes: `auth` (`/login`, `/logout` + security events), `system` (`/healthz`, `/`, `/system`), `queue` (`/dashboard` + `/queue` alias, partial rows), `upload` (`/upload`), `trunks` (`/trunks`, `/trunks/sync`), `jobs` (`/jobs/{id}`, `/understood`, `/mapping`, preview/diff/files/history partials, `/delete` confirm page, `/discard`, file remove, retry/approve/reject/schedule/rollback), `learning` (`/learning`, profile/global-alias/alias toggle + keep, `/learning/aliases`), `audit` (`/audit`), Jinja templates (macros, dashboard, upload, trunks, jobs with breadcrumb + status partial) + vendored HTMX/CSS/JS. |
| `export.py` | `export_run_log()` — writes `assignments.csv` + `deck_responses.csv` into `data/exports/` (PROJECT_PLAN §4.1), prefixing any formula-like cell with `'`. Read-only on the data dir. |
| `prompting.py` | `make_ask()`, `ask_required()`, `ask_confirm()`, `ask_choice()`, and `ask_prefilled()`. The selector is a boxed panel (notes right-aligned to the border, selected row filled edge-to-edge) with a footer advertising only bindings that work: arrows/j/k, Home/End, 1-9, Enter, `Q` (the Quit row when the menu has one, else abort), `H`/`?` for a help overlay, Ctrl-C. There is also a pre-filled line editor, a `_select_many`/`ask_many` picker for the inbox, and non-tty/EOF → `MissingInput`. ESC/Q raise `domain.Cancelled` (deliberately not a `ValueError`, so it is never confused with `MissingInput`). All prompts lead with `▸` (`console.lead`); none use `?`. |
| `inputs.py` | `resolve_inputs(files)` — the named paths, or every deck in `inbox/` — and `scan_folder()`. |
| `trunks.py` | `choose_trunk(portal, wanted, ask)` → `(trunk, carrier_name)`: exact name match, else a numbered menu. Ambiguous names always reach the menu. |
| `report.py` | `print_report()` - the run log printed before anything is created. It prints the first five converted rows (`_print_preview`) so the human reviews real prefixes and rates, not a row count. `print_diff()` renders the rate diff against the live deck. Plus `print_first_error()`. |
| `panel.py` | The control-panel views: status box, deck history, trunk status, assignment rows and the right-hand menu notes. No writes; the CLI passes its `Portal` factory in so tests can still substitute one. Keeping these out of `dumm_e.py` lets `--version`/`--status` stay lightweight. |
| `publish.py` | `publish()` — reuse-or-create the deck (never a duplicate), upload each CSV, append the raw response to `deck_responses.jsonl`, and delete a deck created in this run if the upload failed. **Verifies the import**: it counts the *records* in the file it just wrote (via `csv.reader`, so a quoted newline is one record, not two) and compares that to the switch's `imported`. `errors == 0` is not proof of a full import, so a shortfall sets `PublishResult.partial`, fails the run, and deliberately keeps the deck (deleting a partially-filled deck would destroy the evidence) so the caller does not archive the sources. **Verifies the reload**: an explicit `reload_pushed: false` warns and sets `PublishResult.reload_pending` without failing — the change is stored but not live. Returns a `PublishResult` carrying the deck id so assignment can follow. A `pending` create intent (`operations.py`) is written before the create call; a crash is resumed by reusing the deck of that name instead of creating a second one. |
| `assignments.py` | SQLite queue (`data/dumm_e.db`, schema v3 with nullable `job_id`): `schedule` (re-schedules failed/cancelled), `schedule_job` + `pending_for_trunk` (atomic cancel+create replacement for dashboard jobs), `due`, atomic `claim`, `finish`, `reclaim_stale`, `list_all`, `cancel`, `get`, `set_previous_deck`, `mark_rolled_back`. `previous_captured` separates "the trunk had no deck" from "we never looked", which is what makes rollback safe. WAL + short transactions so the CLI and the worker can share it. **`_migrate` returns immediately when `PRAGMA user_version` is already current** — writing it is a transaction with an fsync, and `connect()` runs on every queue read, so an unconditional write cost ~75 ms per call against a 0.15 ms SELECT. |
| `setup_check.py` | The cold-start gate: are portal credentials present, and is the inbox usable? `blocking()` is true only for a real blocker. Run at launch so a fresh clone is told what is missing before it picks files and a trunk, instead of failing later. |
| `scheduling.py` | `schedule_after_upload()` — the separate prompt: **date and time**, both pre-filled (the effective date, and the current clock time), both validated so a typo re-prompts. The picker speaks local time and converts once into the queue's UTC instant via `dates.to_local_instant`; the confirmation shows both zones. `--assign-date` alone still means 00:00 UTC, so existing automation keeps its meaning. Past instants assign immediately. |
| `worker.py` | `run_due()` / `run_job()` — verify the deck, PATCH `rate_deck_id`, **read the trunk back and require it to point at the deck** (PROJECT_PLAN I6; a silent no-op fails the job), exponential retry (up to 3×), reclaim stale jobs, audit to `data/assignments.jsonl`, and report each job. For assignments linked to a dashboard job it records `previous_deck_id` and moves the job `scheduled → active` after a verified activation. `rollback_job()` reverses a completed assignment: restores the recorded `previous_deck_id` (or clears the field), reads the trunk back to confirm, stamps `rolled_back_at`, then deletes the rolled-back deck only when Dumm-E created it and no trunk (outbound/inbound) still references it (recording `deck_deleted` / `deck_delete_skipped` / `deck_delete_error`; rollback still succeeds if kept), and audits it. It refuses when the job never completed, when no prior deck was captured, when the trunk has been re-pointed since, or when the read-back does not match — overwriting newer state with history is worse than doing nothing. |
| `scheduler.py` | One interface, two supervisors. `backend()` is the only place that branches: `schtasks` on Windows, a continuous systemd user service on Linux, `unsupported` otherwise. `task_status()` / `installed()` / `worker_health()` / `install(interval_minutes)` / `remove()` behave identically either way, so the control panel never checks the OS. The run interval (5/10/15/20/30/60/120 min) applies to the Windows Task Scheduler path and is saved in `state.json`; Linux runs a ~15 s tick service and reports health via the DB heartbeat. Reads back enabled state, last run and last exit code so the UI reports real worker health rather than mere registration. A non-US Windows date format is reported as a locale problem rather than “never ran”. Also usable as `python scheduler.py status` / `install --interval 15`, and `python dumm_e.py --status` prints the same health for scripts/SSH. |
| `worker_schedule.py` | Pure translation between a chosen interval and each scheduler's language: `schtasks_args()` (`/SC MINUTE /MO 15`, `/SC HOURLY /MO 1`) and `on_calendar()` (`*-*-* *:00/15:00`, `hourly`). `normalise()` snaps any stray value to an allowed slot, so a hand-edited state file can never produce a schedule the backends cannot express. No I/O. |
| `worker_check.py` | The read-only self-check (`--test-worker`, or Worker Settings → Test Worker). Returns `Check(name, level, detail)` rows for: scheduler present, installed, enabled, survives logout, next run/interval (Windows) or the DB heartbeat (Linux continuous service), active TUI/tray session (Windows), queue readable, and a real portal login. Nothing is created, claimed or assigned. Exit code is non-zero when any check fails, so it doubles as a health probe. |
| `portal_contract.py` | Read-only portal API contract probe for `--check-portal`: validates carriers/trunks, selected trunk, active deck metadata/row count, and optionally active-deck rows via export. Never writes to the switch. |
| `session_lock.py` | The cross-process “is a TUI or tray alive?” lock. The panel and tray hold it; on Windows `required()` is true so `--run-scheduled` skips when nobody holds it, stopping the worker when the app is shut down. On a headless Linux host `required()` is false — the continuous systemd service runs unattended. |
| `worker_lock.py` | The single-instance advisory lock (`data/worker.lock`) held by `daemon.run_forever` (`--worker`). A second worker refuses to start (exit 2) instead of claiming the same commands and due assignments; the OS releases the lock automatically if the process dies. |
| `tray.py` | Windows system-tray daemon: holds the session lock, offers Open Control Panel / Run Due Assignments / Quit, and disappears when Quit is chosen. |
| `systemd_timer.py` | The Linux half: generates the continuous `dumm-e-worker.service` (`Type=simple`, `ExecStart=... dumm_e.py --worker`, `Restart=on-failure`, logs to `logs/worker.log`), retires the legacy hourly timer/oneshot, enables it with `systemctl --user`, reads back `ActiveState`/`SubState`/`ExecMainStartTimestamp`/`ExecMainStatus` + lingering; active=ok, failed=fail. An unreachable user D-Bus is an actionable error. |
| `pipeline.py` | `convert_files()` — six named steps: read, billing cycle, convert, merge, validate, date, stamp, write. Returns a `Conversion`. No network. The billing cycle is **remembered per trunk** in `state.json` (`billing_cycle:<trunk>`, global as fallback; `_ask_billing_cycle` puts the last answer first and pre-selects it, so a repeat run is one Enter); `--billing-cycle` overrides without teaching. |
| `portal.py` | The only module with portal URLs. Login, list carriers/trunks/decks, find a deck by name, get a deck/trunk, `get_trunk_active_deck_id`, `get_deck_rows` (the active deck's rates, for the diff — paginated past the 50k list guard), `assign_rate_deck` (PATCH `rate_deck_id`), create a deck (`lrn_billing=true`), upload a CSV via the async import job and poll it, delete a deck (orphan cleanup). |
| `dumm_e.py` | The Dumm-E CLI: argument parsing (`--version` prints one plain line and `--status` prints worker health, both without a banner or setup prompt; `--dry-run` converts and validates without touching the portal, `--no-diff` skips the active-deck comparison, `--status --json` emits a machine-readable probe, `--worker` runs the continuous dashboard worker, and `--hash-password` prints a `WEB_PASSWORD_HASH`), the control panel (Convert & Upload Ratedeck / What's Live / Scheduled Assignments / Run Due / Worker Settings / Open Folders / Quit) with submenus, wiring, and the exit code. There is **no in-app login**: credentials are edited in `.env` by hand, and `_needs_setup` only explains the file. `menu_items()` drops Open Folders where no file manager exists. "Choose files from another folder" uses a native `tkinter` dialog when a display is available and falls back to a typed path otherwise. `_run_action` catches `Cancelled`, so backing out of any submenu or prompt repaints the panel instead of ending the program. `_gather_state()` is cached for `STATE_TTL_SECONDS` and invalidated after every action, so a burst of repaints costs one read. `--run-scheduled` takes a separate presentation path (`_run_scheduled_logged`) that writes one timestamped line per run instead of a banner, because a headless worker's output is read hours later. Panel views live in `panel.py`; `convert_files()` is a lazy wrapper so `--version`/`--status` do not import pandas or the pipeline. The panel releases its session lock on exit and, on Windows, starts the `--tray` daemon. |
| `state.py` | The last-used choices (`last_trunk`, `billing_cycle`, `worker_interval`) in `data/state.json`. A corrupt or unreadable file is ignored rather than fatal - a preference is never worth failing a run over. |

## Data flow

1. **Inputs** — positional paths, or (with none given) every CSV/XLSX/ZIP in the `inbox/` drop
   folder, listed for the human. A double-click of `run.bat` never asks for a path.
2. **Trunk** — `portal.list_carriers()` + `portal.list_trunks()` → numbered menu, or an exact
   case-insensitive `--trunk` match. Ambiguous/absent → show candidates and exit 2.
3. **Convert** — per file: `read_clean` → layout check → `to_template`. A missing billing cycle
   prompts for one (remembered per trunk) and feeds it as the trunk-config default.
   A zip holding several CSVs, or a workbook with several sheets, is settled by asking the human;
   headless it stops with `UnknownLayout` naming every candidate rather than guessing one.
4. **Validate** — errors abort (no file written, nothing uploaded); warnings are printed. The
   check runs **twice** — once before the effective date is stamped and once after — and either
   pass can stop the run. A `Conversion` therefore never carries both written files and an error.
5. **Effective date** — first non-empty value from the converted deck; else prompt. Stamped into
   `effective_date` so the file and the deck name agree.
6. **Merge** — more than one file prompts merge on/off (or `--merge`/`--no-merge`). Distinct prefixes
   merge cleanly; overlapping prefixes fail the duplicate-prefix check.
7. **Write** — `inbox/converted/<stem>.converted.csv` (or `<stem>_merged.converted.csv`).
8. **Report** — always printed: trunk, carrier, deck name `[Trunk] MM/DD/YYYY`, LRN, files, rows, issues.
8.5. **Rate diff** — when the trunk already has a deck and `--no-diff` is not set, `get_deck_rows`
   downloads it and `diff.compare_files` reports new/removed/changed prefixes, up/down rate cells and
   the largest moves; a deck under 70% of the active one adds the `delta_as_full` warning. Advisory
   only: a read failure warns and continues.
9. **Publish** — `find_deck_id` (reuse or abort; never a duplicate) → else `create_rate_deck` → append
   the raw response to `deck_responses.jsonl` → `upload_rate_deck` per file → **verify the import**.
   A warning-only deck asks for confirmation first; a validation error stops the run before this step.
   There is no separate dry-run stage. If an upload fails, a deck created **in this run** is deleted so
   it is never left empty on the switch (a reused pre-existing deck is left alone). After a successful
   upload, the run's `inbox/` originals move to `inbox/processed/`.

   The import is verified, not assumed: the record count of the file actually written (via
   `csv.reader`, so a quoted newline is one record) is compared to the switch's `imported`.
   `errors == 0` is not proof, so a shortfall fails the run, **keeps** the deck (deleting it would
   destroy the evidence) and does not archive the sources. A `reload_pushed: false` warns without
   failing — the change is stored but may not be live.
10. **Schedule assignment (separate)** — after a successful upload, ask *"schedule this deck for a
    date and time?"*; a yes prompts for a **date** (pre-filled with the deck's effective date) and a
    **local time** (pre-filled with the clock), both validated. `to_local_instant` converts once into
    the queue's UTC instant. `--no-assign` skips it; `--assign-date`/`--assign-time`/`--assign-now`
    bypass the prompts.
11. **Worker** — `python dumm_e.py --run-scheduled` (at the configured interval: Task Scheduler on
    Windows, a systemd user timer on Linux, or plain cron) assigns every due job: verify the deck is
    enabled with rates, PATCH `rate_deck_id` onto the trunk, retry 3×, and append the result to
    `data/assignments.jsonl`. Jobs already pointing at the deck are a no-op.

## Portal API (all under `{PORTAL_BASE_URL}/api/admin/v1/`)

| Method | Path | Used for |
|---|---|---|
| POST | `session/login` | cookie session |
| GET | `carriers?limit&offset` | carrier names |
| GET | `carrier-trunks?limit&offset` | trunk menu |
| GET | `carrier-trunks/{id}` | read a trunk (current `rate_deck_id`) |
| PATCH | `carrier-trunks/{id}` | assign a deck via `rate_deck_id` |
| GET | `rate-decks?limit&offset` | duplicate-name check |
| GET | `rate-decks/{id}` | verify a deck before assigning |
| POST | `rate-decks` | create deck (`lrn_billing: true`) |
| DELETE | `rate-decks/{id}` | remove a deck left empty by a failed upload |
| POST | `rate-decks/{id}/rates/import` | multipart upload (field `file`) → 202 + job id |
| GET | `jobs/{id}` | poll the import job until `done` |

Details and sample payloads: `docs/Learnings.md`.

## Tests

`tests/` is fully offline and one file per module, so a failure names the piece that broke:

| Test file | Covers |
|---|---|
| `test_convert.py` | cleaner/mapper/validator end to end on the real fixtures, ambiguous zip/sheets |
| `test_dates.py` | every carrier date format, passthrough, `to_iso` errors |
| `test_ui.py` | alignment, colour on/off, ASCII fallback, panel widths, spinner clear |
| `test_domain.py` | deck naming, billing cycle, `needs_billing_cycle` |
| `test_diff.py` | rate diff counts, Decimal equality/moves, largest-move order, Full/Delta warning |
| `test_golden.py` | each real fixture converts byte-for-byte to `tests/golden/**/expected.csv` |
| `test_operations.py` | the create-deck intent log and resuming an interrupted create (no duplicate) |
| `test_export.py` | CSV run-log export: headers, rows, formula-safe cells, empty logs |
| `test_db.py` | dashboard migrations, pragmas, once-per-path schema init, coexistence with the assignments queue |
| `test_jobs.py` | state machine: every allowed edge, disallowed raises, audit rows, files |
| `test_commands.py` | command queue enqueue/claim/finish/stale reclaim |
| `test_health.py` | heartbeat thresholds and system facts |
| `test_daemon.py` | tick heartbeat/idle/due assignments/commands, loop survives a raising tick |
| `test_web_security.py` | scrypt hashes, credential check, throttle window, CSRF helpers, CLI hash |
| `test_web_shell.py` | auth coverage of every route, CSRF, login throttle, headers, /system, errors |
| `test_uploads.py` | upload filename whitelist, streaming hash/size cap, archive path/commit, duplicate lookup |
| `test_queue_store.py` | queue attention ordering, filters/search, pagination |
| `test_web_d1.py` | queue page/filter/partial poll/pagination, trunks sync, upload/archive/duplicate prompt, job pages |
| `test_job_runner.py` | conversion/findings/understood fields, needs_input cases, reprocessing |
| `test_preview.py` | CSV paging, bounds, total hint, 100k-row speed budget |
| `test_web_d2.py` | status polling/286/retry, Understood edits+requeue, Preview/findings/rows, downloads, history, escaping |
| `test_diff_runner.py` | diff counts/terms/averages, unavailable active deck, no active deck |
| `test_diff_store.py` | diff query filters/sort/pagination and 100k-row speed budget |
| `test_web_d3.py` | diff page header/cards/banner/filters/sort/pagination, CSV guard, 100k speed |
| `test_job_publisher.py` | publish create/upload/verify, collision/name mismatch, row mismatch, upload errors, resume |
| `test_web_d4.py` | approve panel/blockers/rules, reject, state guards, CSRF, polling states |
| `test_schedule_store.py` | job-linked assignments, replacement atomicity, running block, migration |
| `test_web_d5.py` | schedule panel/echo/validation/replace/cancel, rollback typed confirmation/double-submit, system commands |
| `test_learning_store.py` | fingerprints, carrier-scoped profiles, alias CHECK/scoping/toggles, review-needed flags |
| `test_mapping_runner.py` | mapper column_map/transforms, job mapping vs learned profile, disabling restores needs_input |
| `test_web_d6.py` | mapping tab/preview/validation/remember flow, Learning page/aliases/review flag, Audit filters/pagination |
| `test_backup.py` | online backup/validation/rotation, restore safety copy, CLI backup/verify/restore flags |
| `test_retention.py` | archive cleanup plan/dry-run/apply + CLI |
| `test_deck_retention.py` | Dumm-E switch deck plan/apply/protection/refusal + local per-trunk archive pruning |
| `test_timing.py` | timing record/summarize/disable/rotate/portal endpoint normalization/CLI report |
| `test_activity.py` | background activity labels (conversion/diff/command/idle/down), `/partial/activity` auth+fragment, loading/progress markup |
| `test_portal_contract.py` | read-only portal contract probe success/failure/row-shape/missing trunk/no active deck and CLI flags/output |
| `test_notify.py` | Slack/Discord/webhook/Telegram payloads, secret redaction, best-effort error paths, rollback/publish hooks |
| `test_missed_schedule.py` | 24h missed-schedule boundary, retry-time semantics, dashboard job return-to-uploaded, notice |
| `test_worker_log.py` | JSONL emit/tail, malformed-line skipping, tick job/error/failure structured events |
| `test_diff_runner.py` (extended) | disk cache persistence/expiry/count invalidation/corruption, progress callback, stale-diff guard |
| `test_daemon.py` (extended) | `DiffDispatcher` background/progress/duplicate-submit, non-blocking tick with diff manager |
| `test_web_d8.py` | Learning keep/disable prompt on rejected/rolled-back jobs, reject notification, system events, skip link/nav/CSS, alias note |
| `test_inputs.py` | named paths, drop-folder scan, empty-inbox message |
| `test_prompting.py` | non-tty / EOF → `MissingInput` |
| `test_trunks.py` | exact match, menu fallback, ambiguous names, refusals |
| `test_report.py` | run-log contents and the failure message |
| `test_publish.py` | create/reuse/abort, upload failure, orphan cleanup, JSONL log, returned deck id |
| `test_assignments.py` | queue scheduling, due selection, atomic claim, status updates |
| `test_assign.py` | schedule prompt, past-date immediacy, worker retries, idempotency, audit |
| `test_pipeline.py` | `convert_files` across all fixtures, prompts injected via `ask` |
| `test_pipeline_steps.py` | each named step (read, billing, merge, date, stamp, write) |
| `test_validator.py` | each `_check_*` rule in isolation |
| `test_portal.py` | HTTP session mock: pagination, retry, trunk read + `rate_deck_id` PATCH |
| `test_dumm_e.py` | `Portal` mocked: create/upload/abort, `--no-assign`, `--assign-date`, `--run-scheduled`, the panel and its actions |
| `test_setup_check.py` | the cold-start gate: missing credentials, missing inbox, which is a real blocker |
| `test_rollback.py` | reversing a completed assignment, and every reason it refuses |
| `test_scheduler.py` | the platform dispatcher, interval building, result-code translation |
| `test_systemd_timer.py` | the Linux units, `systemctl show` parsing, lingering |
| `test_worker_schedule.py` | interval → schtasks args / systemd `OnCalendar`, and back |
| `test_worker_check.py` | the read-only self-check and its verdict |
| `test_state.py` | the tiny JSON store for last-used choices |
| `test_directory.py` | trunk sync stores active-deck billing-cycle hints and tolerates missing/failing deck lookups |
| `test_web_log.py` | web JSONL emit/rotate/tail, secret redaction, bounded traceback, owner-only JSONL mode |
| `test_admin_audit.py` | admin audit emit/records, corrupt lines, best-effort writes |
| `test_web_hardening.py` | login/CSRF/500/mutation request-id correlation, redaction, admin audit deletion/learning events |
| `test_worker_lock.py` | the single-instance `--worker` lock: second holder refused, release re-opens |
| `test_csvsafe.py` | formula-injection guard: plain/numeric pass-through, formula prefixing, quoted newlines |
| `test_approvals.py` | delta ratio threshold, deck-name helper, every approval blocker condition |
| `test_panel.py` | panel clipping, badges, assignment notes, menu notes, deck-history parsing |
| `test_scheduling.py` | local instant defaults/flag date, duplicate active-job refusal, non-interactive skip |

`conftest.py` redirects `DECK_RESPONSES`, `INBOX_DIR`, `CONVERTED_DIR`, `ASSIGNMENTS_DB`,
`ASSIGNMENTS_AUDIT` and `STATE_FILE` into `tmp_path`, so no test touches real data or the network.

## Worker path

The convert path above is one half. The other half runs headless, and has its own modules:

```
   scheduler.py  (Windows: schtasks interval | Linux: continuous systemd user service)
        │
        ├── worker_schedule.py   pure: minutes -> argv / OnCalendar (Windows schedule)
        ├── systemd_timer.py     the Linux backend: dumm-e-worker.service (--worker)
        └── worker_check.py      read-only self-check (--test-worker; heartbeat on Linux)

   dumm_e.py --worker  (continuous, systemd on Linux; writes heartbeat)
        │
        └── daemon.tick()
              ├── health.write_heartbeat()      settings.worker_heartbeat
              ├── assignments.due() -> worker.run_due() -> portal.py PATCH rate_deck_id
              └── commands.claim_next() -> sync_trunks (directory.py) | rollback (worker.py)

   dumm_e.py --run-scheduled  (Windows Task Scheduler / cron one-shot)
        └── worker.py run_due() ──> assignments.py (SQLite queue, data/dumm_e.db)
                              └── portal.py (PATCH rate_deck_id)
                                       └── data/assignments.jsonl (audit)

   webapp/  FastAPI shell ──reads/writes──> db.py (shared data/dumm_e.db)
        │  auth/CSRF/security headers, /healthz, /system
        └── commands.enqueue()  ── worker executes (never a portal call from web)

   setup_check.py  cold-start gate, run before any interactive prompt
   scheduling.py   the date+time prompt; asks_for_instant() is shared with rescheduling
   session_lock.py TUI/tray liveness lock; Windows-only gate on --run-scheduled
   worker_lock.py  single-instance lock for the continuous --worker loop
   tray.py         Windows tray daemon (Open panel / Run Due / Quit)
```

## Known gaps — NOT COMPLETED

Kept here so this file and `IMPLEMENTATION_STATUS.md` cannot drift apart.

| # | Gap | What "done" looks like |
|---|---|---|
| 1 | ~~The systemd path has never run on a real host~~ | **Done (2026-12-15).** Verified on the production VPS; the continuous service is now the Linux backend |
| 2 | ~~`_deck_records()` re-reads the whole `deck_responses.jsonl` on each panel repaint~~ | **Done.** The unused per-repaint count is gone; Deck History reads the log only when opened |
| 3 | ~~`UnknownLayout` messages read like developer prose~~ | **Done.** The message names the expected Prefix / Inter / Intra columns and what to check |
| 4 | `--version`, `.xls`, billing-cycle memory, `--status` and `--dry-run` are **done** — see `IMPLEMENTATION_STATUS.md` §2.7 | — |

The two questions from `AGENTS.md` §9 are answered:

1. **Portal IP restriction: no** (owner, 2026-12-09).
2. **Date conflict:** the flag wins only after explicit confirmation; a rejected or headless
   confirmation stops the run. Mixed dates are put to the human or require `--effective-date`.
