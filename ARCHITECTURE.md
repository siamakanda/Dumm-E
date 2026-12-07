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
| `ui.py` | The only module that decides how things look: a `Dumm-E CLI` wordmark banner, accent-bar headings, aligned fields, a `table()` renderer for the assignment queue, status glyphs (`✓ ⚠ ✗`), ASCII fallback, colour, and the upload spinner. Everything degrades to plain ASCII when stdout is not a terminal or `NO_COLOR` is set, so piped logs stay clean. |
| `dates.py` | `DATE_FORMATS` and the three ways we use them: `to_date` (parse), `to_iso` (our template, raises), `format_carrier_date` (template, passes junk through). |
| `cleaner.py` | `read_clean(path)` → DataFrame of strings. Handles zip, xlsx, UTF-8 BOM, UTF-16, `cp1252`, `#` comment lines (including a header written as a `#` line), blank `,,,` rows, Excel numeric cells (`1201200.0` → `1201200`). Rejects rows with extra non-empty fields. |
| `mapper.py` | Alias table → template. `to_template` is a thin assembly of `_indeterminate_max`, `_default_when_blank`, `_format_dates` and `normalize_prefix` (bare 6-digit NPANXX get `1` prepended). Rates stay exact text; `Decimal` is only used to compare. |
| `validator.py` | `validate` runs one `_check_*` function per rule and collects `Issue`s: `_check_shape` (header, required columns, empty deck — fatal, so it short-circuits), then prefixes, rates, int fields, connect fee, grace time and effective date. Errors block upload; warnings are reported. |
| `domain.py` | The vocabulary the rest shares: `Conversion`, `UnknownLayout`, `MissingInput`, `build_deck_name`, `parse_billing_cycle`, `needs_billing_cycle`. No I/O. |
| `prompting.py` | `make_ask()`, `ask_required()`, `ask_confirm()`, `ask_choice()`, and `ask_prefilled()` (arrow-key menu with an aligned notes column, pre-filled line editor, and non-tty/EOF -> `MissingInput`). All prompts lead with `▸` (`console.lead`); none use `?`. |
| `inputs.py` | `resolve_inputs(files)` — the named paths, or every deck in `inbox/` — and `scan_folder()`. |
| `trunks.py` | `choose_trunk(portal, wanted, ask)` → `(trunk, carrier_name)`: exact name match, else a numbered menu. Ambiguous names always reach the menu. |
| `report.py` | `print_report()` — the run log printed before anything is created — and `print_first_error()`. |
| `publish.py` | `publish()` — reuse-or-create the deck (never a duplicate), upload each CSV, append the raw response to `deck_responses.jsonl`, and delete a deck created in this run if the upload failed. Returns a `PublishResult` carrying the deck id so assignment can follow. |
| `assignments.py` | SQLite queue (`data/dumm_e.db`): `schedule` (re-schedules failed/cancelled), `due`, atomic `claim`, `finish`, `reclaim_stale`, `list_all`, `cancel`, `get`. WAL + short transactions so the CLI and the hourly worker can share it. |
| `scheduling.py` | `schedule_after_upload()` — the separate prompt: date pre-filled with the effective date (00:00 UTC), written to the queue; past dates assign immediately. |
| `worker.py` | `run_due()` / `run_job()` — verify the deck, PATCH `rate_deck_id`, exponential retry (up to 3×), reclaim stale jobs, audit to `data/assignments.jsonl`, and report each job. |
| `scheduler.py` | `task_status()` / `installed()` / `worker_health()` / `install()` / `remove()` — registers the hourly Task Scheduler job (`run.bat --run-scheduled`) via `schtasks`, and reads back whether it is enabled, when it last ran and its last exit code, so the UI can report real worker health rather than mere registration. Also usable as `python scheduler.py status`. |
| `pipeline.py` | `convert_files()` — six named steps: read, billing cycle, convert, merge, validate, date, stamp, write. Returns a `Conversion`. No network. |
| `portal.py` | The only module with portal URLs. Login, list carriers/trunks/decks, find a deck by name, get a deck/trunk, `assign_rate_deck` (PATCH `rate_deck_id`), create a deck (`lrn_billing=true`), upload a CSV via the async import job and poll it, delete a deck (orphan cleanup). |
| `dumm_e.py` | The Dumm-E CLI: argument parsing, the grouped control panel (Convert & Upload Ratedeck / Scheduled Assignments / Run Due / Deck History / Portal Login / Hourly Worker / Open Folders) with submenus, wiring, and the exit code. |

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
10. **Schedule assignment (separate)** — after a successful upload, ask *"assign this deck on a date?"*;
    a yes prompts for a date pre-filled with the deck's effective date (00:00 UTC). The job goes into
    `data/dumm_e.db`; `--no-assign` skips it and `--assign-date`/`--assign-now` bypass the prompts.
11. **Worker** — `python dumm_e.py --run-scheduled` (hourly via Task Scheduler / VPS cron) assigns every
    due job: verify the deck is enabled with rates, PATCH `rate_deck_id` onto the trunk, retry 3×,
    and append the result to `data/assignments.jsonl`. Jobs already pointing at the deck are a no-op.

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
