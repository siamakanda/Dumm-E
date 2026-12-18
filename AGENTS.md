# Dumm-E CLI — carrier rate-deck converter (project spec for coding tools)

You are helping build **Dumm-E CLI**, a small Python CLI for a VoIP carrier. Read this whole file
before every task. For what is already built and what remains, see `IMPLEMENTATION_STATUS.md`.

> **Owner decision 2026-12-15 — the "no web UI" line is superseded.** The product now includes a
> single-operator FastAPI/HTMX dashboard (`webapp/`, `--worker` continuous daemon, design in
> `DASHBOARD_PLAN.md`, status in `IMPLEMENTATION_STATUS.md` §2.10+). The CLI flow below remains
> the original core and is still supported; where the two descriptions differ, the
> dashboard/worker behaviour in `ARCHITECTURE.md` and `IMPLEMENTATION_STATUS.md` is authoritative.
> Email ingestion and LLM orchestration remain out of scope.

## 1. What Dumm-E CLI does
A human updates "the rate deck" on our SBC switch portal
(https://switchportal.instacall.digital, credentials in `.env`: PORTAL_USERNAME / PORTAL_PASSWORD).
Dumm-E CLI automates exactly this, and nothing more:

1. Take the carrier's rate-deck file(s) (CSV / XLSX / ZIP) — from the `inbox/` drop folder when no
   files are named on the command line, otherwise from the given paths.
2. Ask which **trunk** the deck is for (numbered menu, or `--trunk`).
3. Convert the file(s) into **our template** (below), normalising prefixes.
4. Validate them.
5. Ask the human decisions the file cannot answer: billing cycle, effective date, and whether to
   merge multiple files.
6. Create a rate deck named `[Carrier Trunk] MM/DD/YYYY` with **"Use LRN for billing" ticked**, store
   the API response, and upload the converted CSV(s) to that deck.
7. After a successful upload, offer a **separate, explicit assignment step**: ask whether to assign
   the deck to the trunk on a date **and time** (both pre-filled and validated; the time is local
   and converted once to UTC for storage). The job is queued in SQLite and a worker — running at a
   configurable interval (5/10/15/20/30/60/120 min; Task Scheduler on Windows, a systemd user timer
   on Linux, or cron) — assigns it when due by PATCHing the trunk's `rate_deck_id`.
   `--list-assignments` and `--cancel-assignment ID` manage the queue; re-scheduling a failed/cancelled
   job retries it. `--test-worker` self-checks the whole arrangement without changing anything.
   A completed assignment can be **rolled back** from the panel, restoring the trunk's prior deck.
   Failed assignments are listed in the Status panel and can be retried, so a silent failure is
   impossible.
7. **Windows lifecycle:** closing the TUI leaves a system-tray daemon alive (Open Control Panel /
   Run Due Assignments / Quit Dumm-E). The TUI or tray holds `data/session.lock`; the scheduled
   worker (`--run-scheduled`) must skip when neither is alive. Tray → Quit shuts the background
   worker down. Windows is the production target; the worker only runs while the machine is logged
   in.

There is **no email reader and no LLM**. The original CLI stops after upload plus the optional
scheduled assignment described above; the owner-approved dashboard (`webapp/`) layers a browser
queue/approval flow on top of the same converter and worker (see the note at the top).

Test trunk on the switch: **BTCL TNT TRUNK**. Never test uploads on any other trunk.

## 2. Safety rules (hard)
- The portal is **live billing infrastructure**. A run goes straight through to create + upload;
  the only stops are a **validation error** (nothing is written) and an **existing deck name**
  (choose reuse or abort — never a duplicate deck).
- If anything is ambiguous (trunk not found, unknown column layout) -> **stop and show the human**.
  Never guess and never upload an invalid deck.
- Never print, log or commit secrets. `.env` is git-ignored. Do not hardcode credentials.
- All portal endpoint paths live **only** in `portal.py`. The default portal base URL is set in
  `config.py` (`PORTAL_BASE_URL`, overridable from `.env`); no other module builds portal URLs.
- Keep the switch's deck-creation response — append it to `data/deck_responses.jsonl`.
- Converted and merged decks are written to `inbox/converted/`.
- After a fully successful upload, move the run's inbox originals to `inbox/processed/` (never
  explicit paths outside the inbox), so a re-run does not re-upload them.
- Warnings must be confirmed interactively before upload (non-interactive runs proceed and log).
- Assignment never runs automatically on upload: it is a separate step, and `--no-assign` disables it.
  Record the trunk's previous `rate_deck_id` before PATCHing so the change can be rolled back.
  Keep the assignment response in `data/assignments.jsonl`; the queue lives in `data/dumm_e.db`.

## 3. Our template (output format)
Header, exactly, in this order:
`prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date`

Rules (decided by the business, do not change):
- `inter_rate`, `intra_rate`, `indeterminate_rate` come from the carrier.
- If the carrier gives **no** indeterminate rate: `indeterminate_rate = MAX(inter_rate, intra_rate)`
  (compare as `Decimal`; output the original text of the larger value).
- `destination` is **always the literal `NANPA`** (ignore the carrier's destination names).
- `prefix`: prepend country code `1` to bare 6-digit NPANXX codes (`201555` -> `1201555`). Leave
  prefixes of any other length untouched — the validator warns about those instead.
- `connect_fee`: carrier value if present else `0`.
- `init_duration` / `increment`: carrier value if present, else the billing cycle the human supplies
  (usually `12/6`).
- `grace_time`: carrier value if present, else blank.
- `effective_date`: the carrier/file date if present, else the date the human supplies. ISO
  (`YYYY-MM-DD`) in the CSV; deck names use `MM/DD/YYYY`.
- The **file name is NOT the effective date** (ANI file is named 10_28 but is effective Oct 29).
- Read every CSV as **text** (`dtype=str`). Never convert rates to float and write them back (keep
  `0.0012` as `0.0012`). Use `Decimal` only for comparisons.

## 4. Carrier file quirks (see `tests/fixtures/`, these are real samples)
| File | Layout | Notes |
|---|---|---|
| `ANI_*` | `Prefix,Destination,Inter Rate,Intra Rate,Indeterminate Rate,Connect Fee,Init Duration,Increment,Grace Time` | has everything except effective date (email says effective Oct 29) |
| `DIAL_WORLD__Prefix_6060_*` | already template-like (snake_case, no effective_date) | effective 2026-11-01 |
| `RATES-CONVO_*` | `Name,Dialcode,Rate (inter),Intrastate,Indeterminate,Min Dur,Inc Dur,Effective Date` | UTF-8 **BOM**; same rates as Dial World 6060 in another layout |
| `BLC_Platinum_Plus_*` | `1NPANXX,Interstate,Intrastate,Effective Date` | no indeterminate/connect/init/increment; thousands of blank `,,,` rows; comes as a zip |
| `Fractel-*` | 7 lines starting with `#`; the real header is itself a `#` line: `# Code, Interstate, Intrastate, Indeterminate, Destination, EffectiveDateUTC` | date like `11/1/2026 0:00`; no connect/init/increment |

Cleaning requirements: strip BOM, trim whitespace in headers/cells, drop fully blank rows (`,,,`),
drop `#` comment lines but **detect a header written as a `#` line**, handle `.zip` (extract the CSV),
handle `.xlsx` too. Legacy `.xls` is **not** supported: it needs `xlrd`, which is not a dependency,
so it is refused with `unsupported file type` rather than failing inside pandas.

**Verified expectation (must be a test):** converting `BLC_Platinum_Plus_Q3_2026_11_02.csv` produces rows
`1201200,NANPA,0.0012,0.0012,0.0012,0,12,6,,` / `1201201,...0.00234...` / `1201202,...0.0012...`.
Also test: CONVO and Dial World 6060 produce identical prefix/inter/intra values for shared prefixes.

## 5. Architecture
```
config.py     .env + paths + conversion defaults
ui.py         terminal presentation: alignment, colour, glyphs, spinner
dates.py      carrier date formats -> date / ISO string
cleaner.py    messy CSV/XLSX/ZIP -> clean DataFrame of strings
mapper.py     column aliases -> template DataFrame (+ prefix normalization)
validator.py  checks (section 6), one _check_* per rule -> list of Issues (error/warn)
domain.py     shared vocabulary: Conversion, errors, deck naming, billing cycle
prompting.py  interactive prompts (and what "no human available" means)
inputs.py     named files, or scan the inbox drop folder
trunks.py     trunk selection: exact match or numbered menu
pipeline.py   offline orchestration: read -> prompt -> convert -> validate -> write
report.py     the run log
publish.py    create/reuse the deck and upload the CSV(s)
assignments.py  SQLite queue of scheduled assignments (status, retries, rollback snapshot)
scheduling.py   assignment prompt: date + time (local, stored as UTC) -> queue
worker.py     due worker: PATCH the trunk's rate_deck_id, retries, audit, rollback
setup_check.py  cold-start gate: credentials + inbox, reported before any prompt
scheduler.py  install/remove the worker at a chosen interval: schtasks on Windows, systemd on Linux
worker_schedule.py  interval (5/10/15/20/30/60/120 min) -> schtasks args / systemd OnCalendar
worker_check.py     read-only self-check: --test-worker proves the worker will actually fire
systemd_timer.py  the Linux backend: generates + enables the .service/.timer units
state.py      last-used UI choices (data/state.json)
worker_lock.py  single-instance lock held by --worker (data/worker.lock)
web_log.py    structured web/security JSONL events (logs/web.jsonl) + request metadata/redaction
admin_audit.py  append-only admin audit JSONL (task deletes, learning changes)
deck_ownership.py  SQLite ledger of Dumm-E-created decks (rollback/discard safety)
self_test.py  --self-test end-to-end scratch deck round trip on BTCL TNT TRUNK only
portal.py     switch portal JSON API client (ONLY place with endpoints)
dumm_e.py     terminal CLI: argument parsing, wiring, exit code
tests/ + tests/fixtures/   one test file per module
```
Pipeline: `files -> cleaner -> mapper -> validator -> (human: billing cycle / date / merge) ->
run log -> portal create deck -> portal upload -> (separate) schedule assignment -> worker PATCH`,
with converted CSVs written to `inbox/converted/`.

## 6. Validator checks
Required columns present; prefixes digits-only and (warn) 7 digits starting with 1; no duplicate
prefixes; rates numeric and >= 0; no empty rates; init_duration/increment are positive integers;
connect_fee / grace_time sane; effective_date parses; output header equals the template exactly.
Errors block upload; warnings are printed in the run log.

## 7. Coding conventions
Python 3.11+, type hints, small functions, `pandas` (all `dtype=str`), `pytest` for tests. Every module
gets tests using fixtures; no test may hit the live portal (mock it). Keep dependencies minimal and
listed in `requirements.txt` (all offline except `portal.py`).

## 8. How to work (for the tool)
1. Restate the acceptance criteria. 2. Write/extend tests first. 3. Implement. 4. Run `pytest`, fix,
repeat. 5. Summarize what changed and what is still uncertain. Do not add features beyond section 1.
If a requirement conflicts with this file, **ask** instead of choosing.

## 9. Owner decisions (answered 2026-12-09)
1. The portal is **not** restricted by IP.
2. If the file's date column and a user-supplied `--effective-date` disagree, the flag wins only
   after an explicit confirmation. A rejected confirmation, or a headless run that cannot confirm,
   stops the run. Several distinct dates in one file/merge stop and ask, or require
   `--effective-date`.
3. **Dashboard + continuous worker (2026-12-15):** the "no web UI" restriction is superseded by
   `DASHBOARD_PLAN.md` D0–D8; the Linux VPS continuous systemd service is the production worker
   target. Email/AI ingestion (D7/M7/M9) stays out of scope.
4. **Filename date hints (2026-12-18):** a date parsed from a rate-deck filename may be prefilled
   only as an untrusted hint (`filename_hint`); if the file itself contains a different or
   unparseable date, processing stops and asks the operator to confirm/change it on Inputs. If the
   file has no date column at all, the filename hint raises a `filename_date_unconfirmed` warning
   that must be acknowledged or corrected on Inputs before approval. The file name is never
   silently authoritative over the file's date column.
5. **Global learned column mappings (2026-12-18):** learned column-name aliases are shared across
   all trunks and carriers; rate-scale/currency transforms stay scoped to the carrier profile.
6. **Task deletion (2026-12-18):** deleting a task from the dashboard is local cleanup only and
   never deletes or changes a switch deck; only safe local states can be deleted. Uploaded or
   scheduled (not yet activated) tasks instead have a **Discard task** action that cancels any
   pending activation and queues a worker command to delete the unactivated deck only when Dumm-E
   created it and no trunk references it (if the switch delete fails, the task stays for retry).
7. **Immediate publish + activate (2026-12-18):** Review may explicitly choose "Approve & publish
   + activate immediately" (separate from the normal approval; uploads never assign automatically).
   For that path the uploaded template keeps the `effective_date` header but leaves every row's
   value blank, while the job's effective date is still required and kept for the deck name; the
   worker activates the deck immediately with read-back and the normal rollback snapshot.
8. **Rollback deck deletion (2026-12-18):** rollback restores the prior deck first, then deletes
   the rolled-back deck only when Dumm-E created it (operations log) and no trunk outbound/inbound
   still references it. If kept or deletion fails, rollback still succeeds and records a warning.
