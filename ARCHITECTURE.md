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
| `validator.py` | `validate` runs one `_check_*` function per rule and collects `Issue`s: `_check_shape` (header, required columns, empty deck — fatal, so it short-circuits), then prefixes, rates, int fields, connect fee, grace time and effective date. Errors block upload; warnings are reported. |
| `domain.py` | The vocabulary the rest shares: `Conversion`, `UnknownLayout`, `MissingInput`, `build_deck_name`, `parse_billing_cycle`, `needs_billing_cycle`. No I/O. |
| `prompting.py` | `make_ask()`, `ask_required()`, `ask_confirm()`, `ask_choice()`, and `ask_prefilled()`. The selector is a boxed panel (notes right-aligned to the border, selected row filled edge-to-edge) with a footer advertising only bindings that work: arrows/j/k, Home/End, 1-9, Enter, `Q` (the Quit row when the menu has one, else abort), `H`/`?` for a help overlay, Ctrl-C. There is also a pre-filled line editor, and non-tty/EOF → `MissingInput`. All prompts lead with `▸` (`console.lead`); none use `?`. |
| `inputs.py` | `resolve_inputs(files)` — the named paths, or every deck in `inbox/` — and `scan_folder()`. |
| `trunks.py` | `choose_trunk(portal, wanted, ask)` → `(trunk, carrier_name)`: exact name match, else a numbered menu. Ambiguous names always reach the menu. |
| `report.py` | `print_report()` — the run log printed before anything is created. It prints the first five converted rows (`_print_preview`) so the human reviews real prefixes and rates, not a row count. Plus `print_first_error()`. |
| `publish.py` | `publish()` — reuse-or-create the deck (never a duplicate), upload each CSV, append the raw response to `deck_responses.jsonl`, and delete a deck created in this run if the upload failed. **Verifies the import**: it counts the *records* in the file it just wrote (via `csv.reader`, so a quoted newline is one record, not two) and compares that to the switch's `imported`. `errors == 0` is not proof of a full import, so a shortfall sets `PublishResult.partial`, fails the run, and deliberately keeps the deck (deleting a partially-filled deck would destroy the evidence) so the caller does not archive the sources. **Verifies the reload**: an explicit `reload_pushed: false` warns and sets `PublishResult.reload_pending` without failing — the change is stored but not live. Returns a `PublishResult` carrying the deck id so assignment can follow. |
| `assignments.py` | SQLite queue (`data/dumm_e.db`): `schedule` (re-schedules failed/cancelled), `due`, atomic `claim`, `finish`, `reclaim_stale`, `list_all`, `cancel`, `get`, `set_previous_deck`, `mark_rolled_back`. `previous_captured` separates "the trunk had no deck" from "we never looked", which is what makes rollback safe. WAL + short transactions so the CLI and the worker can share it. **`_migrate` returns immediately when `PRAGMA user_version` is already current** — writing it is a transaction with an fsync, and `connect()` runs on every queue read, so an unconditional write cost ~75 ms per call against a 0.15 ms SELECT. |
| `setup_check.py` | The cold-start gate: are portal credentials present, and is the inbox usable? `blocking()` is true only for a real blocker. Run at launch so a fresh clone is told what is missing before it picks files and a trunk, instead of failing later. |
| `scheduling.py` | `schedule_after_upload()` — the separate prompt: **date and time**, both pre-filled (the effective date, and the current clock time), both validated so a typo re-prompts. The picker speaks local time and converts once into the queue's UTC instant via `dates.to_local_instant`; the confirmation shows both zones. `--assign-date` alone still means 00:00 UTC, so existing automation keeps its meaning. Past instants assign immediately. |
| `worker.py` | `run_due()` / `run_job()` — verify the deck, PATCH `rate_deck_id`, exponential retry (up to 3×), reclaim stale jobs, audit to `data/assignments.jsonl`, and report each job. `rollback_job()` reverses a completed assignment: restores the recorded `previous_deck_id` (or clears the field), stamps `rolled_back_at`, and audits it. It refuses when the job never completed, when no prior deck was captured, or when the trunk has been re-pointed since — overwriting newer state with history is worse than doing nothing. |
| `scheduler.py` | One interface, two supervisors. `backend()` is the only place that branches: `schtasks` on Windows, a systemd user timer on Linux, `unsupported` otherwise. `task_status()` / `installed()` / `worker_health()` / `install(interval_minutes)` / `remove()` behave identically either way, so the control panel never checks the OS. The run interval (5/10/15/20/30/60/120 min) is passed through `worker_schedule` and saved in `state.json`, so it survives restarts. Reads back enabled state, last run, last exit code **and the interval actually in force**, so the UI reports real worker health rather than mere registration. Also usable as `python scheduler.py status` / `install --interval 15`. |
| `worker_schedule.py` | Pure translation between a chosen interval and each scheduler's language: `schtasks_args()` (`/SC MINUTE /MO 15`, `/SC HOURLY /MO 1`) and `on_calendar()` (`*-*-* *:00/15:00`, `hourly`). `normalise()` snaps any stray value to an allowed slot, so a hand-edited state file can never produce a schedule the backends cannot express. No I/O. |
| `worker_check.py` | The read-only self-check (`--test-worker`, or Worker Settings → Test Worker). Returns `Check(name, level, detail)` rows for: scheduler present, installed, enabled, survives logout, next run in the future, interval actually matches what was chosen, queue readable, and a real portal login. Nothing is created, claimed or assigned. Exit code is non-zero when any check fails, so it doubles as a health probe. |
| `systemd_timer.py` | The Linux half: generates `dumm-e-assignments.service` (`Type=oneshot`) and `.timer` (`OnCalendar=hourly`, `Persistent=true`), writes them to `~/.config/systemd/user/`, then `systemctl --user daemon-reload` + `enable --now`. Reads state back with `systemctl show --timestamp=unix` (epoch seconds, so nothing depends on locale or timezone) and checks `loginctl Linger` — without lingering a user timer dies at logout, so that is surfaced as `interactive_only`, the same warning the Windows interactive-only task gets. |
| `pipeline.py` | `convert_files()` — six named steps: read, billing cycle, convert, merge, validate, date, stamp, write. Returns a `Conversion`. No network. The billing cycle is **remembered** across runs in `state.json` (`_ask_billing_cycle` puts the last answer first and pre-selects it, so a repeat run is one Enter); `--billing-cycle` overrides without teaching. |
| `portal.py` | The only module with portal URLs. Login, list carriers/trunks/decks, find a deck by name, get a deck/trunk, `assign_rate_deck` (PATCH `rate_deck_id`), create a deck (`lrn_billing=true`), upload a CSV via the async import job and poll it, delete a deck (orphan cleanup). |
| `dumm_e.py` | The Dumm-E CLI: argument parsing (`--version` prints one plain line and exits before any banner or setup prompt), the grouped control panel (Convert & Upload Ratedeck / Scheduled Assignments / Run Due / Deck History / Portal Login / Worker Settings / Open Folders) with submenus, wiring, and the exit code. `_gather_state()` is cached for `STATE_TTL_SECONDS` and invalidated after every action, so a burst of repaints costs one read. `--run-scheduled` takes a separate presentation path (`_run_scheduled_logged`) that writes one timestamped line per run instead of a banner, because a headless worker's output is read hours later. |

## Data flow

1. **Inputs** — positional paths, or (with none given) every CSV/XLSX/ZIP in the `inbox/` drop
   folder, listed for the human. A double-click of `run.bat` never asks for a path.
2. **Trunk** — `portal.list_carriers()` + `portal.list_trunks()` → numbered menu, or an exact
   case-insensitive `--trunk` match. Ambiguous/absent → show candidates and exit 2.
3. **Convert** — per file: `read_clean` → layout check → `to_template`. A missing billing cycle
   prompts for one (`12/6`) and feeds it as the trunk-config default.
4. **Validate** — errors abort (no file written, nothing uploaded); warnings are printed.
5. **Effective date** — first non-empty value from the converted deck; else prompt. Stamped into
   `effective_date` so the file and the deck name agree.
6. **Merge** — more than one file prompts merge on/off (or `--merge`/`--no-merge`). Distinct prefixes
   merge cleanly; overlapping prefixes fail the duplicate-prefix check.
7. **Write** — `inbox/converted/<stem>.converted.csv` (or `<stem>_merged.converted.csv`).
8. **Report** — always printed: trunk, carrier, deck name `[Trunk] MM/DD/YYYY`, LRN, files, rows, issues.
9. **Publish** — `find_deck_id` (reuse or abort; never a duplicate) → else `create_rate_deck` → append
   the raw response to `deck_responses.jsonl` → `upload_rate_deck` per file → print imported/errors.
   A warning-only deck asks for confirmation first; a validation error stops the run before this step.
   There is no separate dry-run stage. If an upload fails, a deck created **in this run** is deleted so
   it is never left empty on the switch (a reused pre-existing deck is left alone). After a successful
   upload, the run's `inbox/` originals move to `inbox/processed/`.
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
| `test_convert.py` | cleaner/mapper/validator end to end on the real fixtures |
| `test_dates.py` | every carrier date format, passthrough, `to_iso` errors |
| `test_ui.py` | alignment, colour on/off, ASCII fallback, panel widths, spinner clear |
| `test_domain.py` | deck naming, billing cycle, `needs_billing_cycle` |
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
| `test_dumm_e.py` | `Portal` mocked: create/upload/abort, `--no-assign`, `--assign-date`, `--run-scheduled` |

`conftest.py` redirects `DECK_RESPONSES`, `INBOX_DIR`, `CONVERTED_DIR`, `ASSIGNMENTS_DB` and
`ASSIGNMENTS_AUDIT` into `tmp_path`, so no test touches real data or the network.
