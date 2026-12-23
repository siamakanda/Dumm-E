# Dumm-E CLI — carrier rate-deck converter, dashboard and continuous worker

Dumm-E converts a carrier's rate-deck file (CSV / XLSX / ZIP) into the SBC switch template,
validates it, and uploads it as a new rate deck on the switch portal. A single-operator
FastAPI/HTMX dashboard and continuous worker add a browser queue, review, approval, scheduled
activation, rollback, learning and audit workflow on top of the same converter and queue.

**Core flow:** choose file(s) → choose trunk → convert to the SBC template → validate →
create a rate deck → upload the CSV(s) → optionally schedule activation; a worker assigns due jobs
by PATCHing the trunk's `rate_deck_id` and reads the trunk back to verify it.

The portal is live billing infrastructure, so a run stops before writing anything if the converted
deck fails validation, never creates a second deck with an existing name, and never lets an
assignment run automatically on upload without an explicit operator decision.

**Last updated:** 2026-12-21 · branch `main` · version `3.14.1` · **1493 tests passing** ·
Linux VPS production target behind nginx/TLS.

This is the single combined project document: it merges the former product spec, operator README,
architecture, implementation status, changelog, planning notes, portal learnings, performance notes
and accessibility checklist, with superseded details updated to the current 3.14.1 implementation.

## Contents

1. [Product specification and hard rules](#1-product-specification-and-hard-rules)
2. [Template, carrier files and validation](#2-template-carrier-files-and-validation)
3. [Quick start, CLI usage and options](#3-quick-start-cli-usage-and-options)
4. [Scheduled assignment, worker operations and rollback](#4-scheduled-assignment-worker-operations-and-rollback)
5. [Dashboard web shell, operator guide and deployment](#5-dashboard-web-shell-operator-guide-and-deployment)
6. [Safety guarantees](#6-safety-guarantees)
7. [Terminal output](#7-terminal-output)
8. [Architecture](#8-architecture)
9. [Portal API and switch learnings](#9-portal-api-and-switch-learnings)
10. [Performance profiling](#10-performance-profiling)
11. [Accessibility, mobile and page weight](#11-accessibility-mobile-and-page-weight)
12. [Implementation status, planning notes and roadmap](#12-implementation-status-planning-notes-and-roadmap)
13. [Tests](#13-tests)
14. [Repository layout](#14-repository-layout)
15. [Release history](#15-release-history)

## 1. Product specification and hard rules

> **Owner decision 2026-12-15 — the old "no web UI" restriction is superseded.** The product now
> includes the single-operator FastAPI/HTMX dashboard (`webapp/`, `--worker` continuous daemon).
> The CLI flow remains the original core and is still supported; where older descriptions differ,
> the dashboard/worker behaviour documented here is authoritative. Email ingestion and LLM
> orchestration remain out of scope.

### What Dumm-E CLI does

A human updates "the rate deck" on our SBC switch portal
(https://switchportal.instacall.digital, credentials in `.env`: `PORTAL_USERNAME` / `PORTAL_PASSWORD`).
Dumm-E automates exactly this, and nothing more:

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
   and converted once to UTC for storage). The job is queued in SQLite and a worker — continuous
   systemd user service on the Linux VPS, or Task Scheduler on Windows / cron one-shot — assigns it
   when due by PATCHing the trunk's `rate_deck_id`. `--list-assignments` and
   `--cancel-assignment ID` manage the queue; re-scheduling a failed/cancelled job retries it.
   `--test-worker` self-checks the whole arrangement without changing anything. A completed
   assignment can be **rolled back** from the panel, restoring the trunk's prior deck. Failed
   assignments are listed in the Status panel and can be retried, so a silent failure is impossible.
8. **Windows lifecycle (optional local desktop):** closing the TUI leaves a system-tray daemon alive
   (Open Control Panel / Run Due Assignments / Quit Dumm-E). The TUI or tray holds `data/session.lock`;
   on Windows the scheduled worker (`--run-scheduled`) must skip when neither is alive. Tray → Quit
   shuts the background worker down. Production runs on the Linux VPS where the continuous systemd
   service runs unattended and the session-lock gate is Windows-only.

There is **no email reader and no LLM**. The original CLI stops after upload plus the optional
scheduled assignment described above; the owner-approved dashboard (`webapp/`) layers a browser
queue/approval flow on top of the same converter and worker.

Test trunk on the switch: **BTCL TNT TRUNK**. Never test uploads or assignments on any other trunk.

### Safety rules (hard)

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
- Delete a rolled-back/unactivated deck only when Dumm-E created it (durable `owned_decks` ledger
  with operations-log fallback) and no trunk outbound/inbound still references it.

### Owner decisions

1. **Portal IP restriction (2026-12-09):** the portal is **not** restricted by IP.
2. **Effective-date conflict (2026-12-09):** if the file's date column and a user-supplied
   `--effective-date` disagree, the flag wins only after an explicit confirmation. A rejected
   confirmation, or a headless run that cannot confirm, stops the run. Several distinct dates in one
   file/merge stop and ask, or require `--effective-date`.
3. **Dashboard + continuous worker (2026-12-15):** the old "no web UI" restriction is superseded by
   the lightweight dashboard plan (D0–D8); the Linux VPS continuous systemd service is the
   production worker target. Email/AI ingestion (D7/M7/M9) stays out of scope.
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
   created it (tracked in the `owned_decks` ledger) and no trunk references it (if the switch delete
   fails, the task stays for retry).
7. **Immediate publish + activate (2026-12-18):** Review may explicitly choose "Approve & publish
   + activate immediately" (separate from normal approval; uploads never assign automatically). For
   that path the uploaded template keeps the `effective_date` header but leaves every row's value
   blank, while the job's effective date is still required and kept for the deck name; the worker
   activates the deck immediately with read-back and the normal rollback snapshot.
8. **Rollback deck deletion (2026-12-18):** rollback restores the prior deck first, then deletes
   the rolled-back deck only when Dumm-E created it (durable ownership ledger / operations log) and
   no trunk outbound/inbound still references it. If kept or deletion fails, rollback still succeeds
   and records a warning.

### Coding conventions and working agreement

- Python 3.11+, type hints, small functions, `pandas` (all `dtype=str`), `pytest` for tests.
- Every module gets tests using fixtures; no test may hit the live portal (mock it).
- Keep dependencies minimal and listed in `requirements.txt` (all offline except `portal.py`).
- Write/extend tests first, implement, run `pytest` and `ruff`, repeat; summarize what changed and
  what is uncertain. Do not add features beyond the product scope; if a requirement conflicts with
  the product spec, ask instead of choosing.

## 2. Template, carrier files and validation

Exactly these columns, in this order:

```
prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date
```

- `prefix` — bare 6-digit NPANXX codes get the country code prepended (`201555` → `1201555`).
- `destination` — always the literal `NANPA`.
- `indeterminate_rate` — the carrier value, else `MAX(inter_rate, intra_rate)`.
- `connect_fee` — carrier value, else `0`. `grace_time` — carrier value, else blank.
- `init_duration` / `increment` — carrier value, else the billing cycle you supply (`12/6`).
- `effective_date` — the carrier/file date if present, else the date you supply (ISO in the CSV).

Rates are kept as exact text (`0.0012` stays `0.0012`); `Decimal` is used only to compare.

### Carrier file quirks (real samples in `tests/fixtures/`)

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

**Verified expectation (covered by tests):** converting `BLC_Platinum_Plus_Q3_2026_11_02.csv`
produces rows `1201200,NANPA,0.0012,0.0012,0.0012,0,12,6,,`,
`1201201,...0.00234...`, `1201202,...0.0012...`. CONVO and Dial World 6060 produce identical
prefix/inter/intra values for shared prefixes. Additional handling: UTF-8 BOM, UTF-16, `cp1252`,
`latin-1`; Excel artefacts (`1201200.0` → `1201200`, `1E-05` → `0.00001`); a row wider than the
header is an error, not a silent truncation. Ambiguous multi-CSV ZIPs or multi-sheet workbooks are
settled by the human interactively; headless they raise `UnknownLayout` naming every candidate.
Recognised carrier date formats include ISO, `%m/%d/%Y`, `%m/%d/%y`, `%m/%d/%Y %H:%M` and Fractel's
`#`-header UTC form.

### Validator checks

Required columns present; prefixes digits-only and (warn) 7 digits starting with 1; no duplicate
prefixes; rates numeric and >= 0; no empty rates; init_duration/increment are positive integers;
connect_fee / grace_time sane; effective_date parses; output header equals the template exactly.
Errors block upload; warnings are printed in the run log and confirmed interactively.

The validator runs `_check_*` functions emitting **17 distinct issue codes** (12 errors, 5 warnings;
`delta_as_full` is added by the rate diff):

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
| warn | `delta_as_full` | the new deck covers <70% of the active deck's prefixes (rate diff) |

A per-minute rate above `MAX_RATE_WARN` (default `0.50`) is usually a typo or the wrong carrier
file. Formula-like cells are a validation error so a spreadsheet cannot execute uploaded content.

## 3. Quick start, CLI usage and options

### Quick start (Windows)

Requires **Python 3.11 or newer**.

```powershell
cd G:\Workspace\Learn_Dev\Dumm-E
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env        # then fill in PORTAL_USERNAME / PORTAL_PASSWORD
```

### Quick start (Linux / server)

The same app runs headless on a server; only the worker supervisor differs.

```bash
cd /root/Dumm-E
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then fill in PORTAL_USERNAME / PORTAL_PASSWORD
```

`run.sh` and `install.sh` are the Linux counterparts of the `.bat` files. Both use `.venv` when
present, and `run.sh` refuses to start if Python or the dependencies are missing.

#### First run

If the portal login is missing, the app says so **before** asking you to pick files or a trunk, and
names the exact file to edit:

```text
  ▍ First Run Setup
  ╭─ Setup ─────────────────────────────────────────────────────────────────╮
  │ Portal login  PORTAL_USERNAME / PORTAL_PASSWORD are blank in .env       │
  │ Inbox         empty, ready at C:\...\Dumm-E\inbox                       │
  ╰─────────────────────────────────────────────────────────────────────────╯

  edit the file above, set both values, then run again
```

Portal credentials live in `.env` and are edited by hand; the interactive CLI has **no in-app
login** prompt. The dashboard password can be changed after signing in at **Settings → Dashboard
password** after verifying the current password (stored as a salted scrypt hash in SQLite;
`.env`'s `WEB_PASSWORD_HASH` is never rewritten and remains the fallback; changing the password
signs out every other dashboard session). The first-run check is
only applied to interactive conversion runs: `--run-scheduled`, `--test-worker`,
`--list-assignments`, `--status` and friends report their own errors and are never blocked behind
a prompt.

### Usage

**Double-click `run.bat`** (Windows) or run **`./run.sh`** (Linux). It opens a control panel:

```text
  ╭─ ◆ Dumm-E CLI v3.14.1 ─────────────────────────── [ control panel ] ╮
  ╰─────────────────────────────────────────────────────────────────────╯
  ╭─ Status ────────────────────────────────────────────────────────────╮
  │ Inbox        empty                                            (0)   │
  │ Pending      1 assignment(s)                                  (1)   │
  │ Worker       ✓ ran 45m ago                                   [OK]   │
  │ Next Run     12/08/2026 01:00                                       │
  │ Last Trunk   BTCL TNT TRUNK                                         │
  ╰─────────────────────────────────────────────────────────────────────╯
  ╭─ Options ───────────────────────────────────────────────────────────╮
  │ Convert & Upload Ratedeck                        Inbox: 2 file(s)   │
  │ What's Live                                                         │
  │ Scheduled Assignments                                  1 Pending    │
  │ Run Due Assignments                                                 │
  │ Worker Settings                                      ✓ ran 45m ago  │
  │ Open Folders                                                        │
  │ Quit                                                                │
  ╰─────────────────────────────────────────────────────────────────────╯
  ↑/↓ Navigate  ·  Enter Select  ·  1-9 Jump  ·  Esc Back  ·  Q Quit  ·  H Help
```

The selected row is filled edge to edge. Keys: **↑/↓** (or `j`/`k`), **Home/End**, **1-9** to jump,
**Enter** to pick, **Esc** to back out of anything, **Q** to quit (or to go back, inside a
sub-prompt), **H** or **?** for help. Colours and box drawing degrade to plain ASCII when the output
is piped or `NO_COLOR` is set, so logs stay clean on a server.

**What's Live** answers "what is on the switch" in one screen: the decks this tool created, and what
each trunk is pointing at right now (including trunks pointing at a deck that was since deleted).
**Open Folders** only appears where a file manager exists — on a headless server the row is omitted,
because printing a path you cannot click is not a feature.

The panel is grouped, and each group is its own small menu that drops back to the panel when you
pick something or hit **Back**:

```
  ╭─ Convert & Upload Ratedeck ─────────────────────────────────────────╮
  │ Convert all inbox files                          Inbox: 2 file(s)   │
  │ Choose which inbox files...                      Inbox: 2 file(s)   │
  │ Choose files from another folder...                                 │
  │ Back                                                                │
  ╰─────────────────────────────────────────────────────────────────────╯
```

**Convert all inbox files** (the default) scans `inbox\`, lists what it found, prompts for the trunk,
billing cycle, effective date and merge, then converts, creates the rate deck and uploads it.
**Choose which inbox files...** opens a picker where **Space** ticks a row, **A**/**N** take
all/none, and **Enter** converts only the ticked files — the rest stay in `inbox\`.
**Choose files from another folder...** opens a native file dialog when the desktop has one, and
otherwise asks for a file or folder path. Converted files are
written to `inbox\converted\`. Other groups: **Scheduled Assignments** (view, cancel, retry,
roll back, **change the date and time** of a queued job, or **Export run log (CSV)** to
`data\exports\`), **Worker Settings** (interval,
self-check, install / remove), **Open Folders** (inbox, converted, processed, logs).

The **billing cycle is remembered per trunk**: each trunk's last choice is pre-selected and listed
first, so a repeat run is one Enter (a trunk with no history falls back to the last global value).
It is saved in `data\state.json`; `--billing-cycle` always overrides it and does not change the
remembered value.

#### Accepted file types

**CSV, XLSX and ZIP.** Legacy `.xls` is refused with `unsupported file type` — reading it needs
`xlrd`, which is not a dependency, and every carrier sample we receive is CSV, XLSX or ZIP.

It uses `.venv` when present, tells you if Python or dependencies are missing, and keeps the window
open.

Prompts lead with `▸` and read as lowercase questions (`▸ trunk`, `▸ billing cycle`); section
headers are capitalised (`▍ Status`, `▍ Options`). When output is piped, `▸` degrades to `>`.

From a terminal you can bypass the menu and pass everything up front. Files given on the command
line override the inbox:

```powershell
python dumm_e.py "tests\fixtures\BLC_Platinum_Plus_Q3_2026_11_02.csv" --trunk "BTCL TNT TRUNK" --billing-cycle 12/6 --effective-date 11/14/2026
```

Multiple files — one converted CSV each, or merged into one:

```powershell
python dumm_e.py a.csv b.csv --trunk "BTCL TNT TRUNK" --merge
python dumm_e.py a.csv b.csv --trunk "BTCL TNT TRUNK" --no-merge
```

Run with no arguments (or with only flags) and it uses the `inbox\` drop folder.

#### Options

| Flag | Purpose |
|---|---|
| `--trunk NAME` | trunk to apply the deck to (else an interactive menu) |
| `--effective-date D` | effective date, e.g. `11/14/2026` (prompted if the file has none) |
| `--billing-cycle I/N` | init/increment, e.g. `12/6` (prompted if the file has none) |
| `--merge` / `--no-merge` | one merged CSV, or one CSV per input (prompted for multiple files) |
| `--out-dir DIR` | where converted CSVs are written (default `inbox/converted/`) |
| `--assign-date D` | schedule the assignment without prompting, e.g. `12/01/2026` |
| `--assign-now` | assign the deck immediately after upload, no prompt |
| `--no-assign` | stop after upload; never schedule an assignment |
| `--dry-run` | convert, validate and write, then stop before creating a deck; no portal side effect |
| `--no-diff` | skip the rate diff against the trunk's currently assigned deck |
| `--version` | print the version and exit (plain one line, no banner) |
| `--status` | print worker health, next run and interval, then exit (0 healthy / 1 unhealthy) |
| `--json` | with `--status`, print one machine-readable JSON object (same exit code) |
| `--tray` | Windows: stay alive with a system-tray icon and hold the worker session lock |
| `--run-scheduled` | one-shot worker: assign every due deck and exit (Windows Task Scheduler / cron) |
| `--worker` | continuous dashboard worker: tick assignments/commands and write the heartbeat |
| `--hash-password` | print a `WEB_PASSWORD_HASH=scrypt$...` line for the dashboard login |
| `--backup-db` | write a consistent SQLite snapshot into `data/backups/` and exit |
| `--verify-backup PATH` | verify a backup file's SQLite integrity/schema and exit |
| `--restore-db PATH --yes [--force]` | restore a backup into the live DB (stop writers first; refuses live worker/web unless `--force`) |
| `--cleanup-archive [--yes]` | dry-run old unreferenced archive files; `--yes` deletes |
| `--prune-decks [--yes]` | dry-run deck retention (assigned + newest 4 Dumm-E decks/trunk, switch + local); `--yes` deletes |
| `--timing-report` | summarize `logs/timings.jsonl` (count/avg/p95/max/total per operation) |
| `--check-portal` | read-only portal API contract probe (metadata/deck reads; optional `--trunk` filter) |
| `--check-portal-export` | with `--check-portal`, also verify active-deck rows via the export path |
| `--self-test` | end-to-end scratch deck round trip on **BTCL TNT TRUNK only**, restores the previous deck and deletes the scratch deck |
| `--verify-latest-backup` | verify the newest snapshot in `data/backups/` |
| `--test-worker` | self-check the worker (scheduler, schedule, queue, login) and exit |
| `--list-assignments` | show scheduled assignments and exit |
| `--cancel-assignment ID` | cancel a pending assignment by id and exit |
| `--assign-time HH:MM` | local time to pair with `--assign-date` (00:00 if omitted) |
| `--menu` | show the interactive control panel |
| `--install-scheduler` / `--remove-scheduler` | install/remove the worker |

#### Preview without uploading

`--dry-run` converts, validates and writes the converted CSV(s), prints the full Run Summary, and
then stops. It never creates a deck, uploads, schedules an assignment, archives a source, or logs
in to the portal:

```powershell
python dumm_e.py "tests\fixtures\BLC_Platinum_Plus_Q3_2026_11_02.csv" --dry-run --trunk "BTCL TNT TRUNK"
```

#### Rate diff before upload

Before creating a deck, Dumm-E reads the deck the trunk is **currently** assigned and compares the
converted rates against it: how many prefixes are new, removed or changed, how many rates moved up
or down, the largest moves, and what percentage of the active deck the new one covers. This turns a
13,000-row file into a reviewable summary and catches a carrier sending the wrong file. The diff is
read-only and advisory — if the active deck cannot be read the run warns and continues; `--no-diff`
skips the download entirely.

When the new deck covers less than `PREFIX_COUNT_FULL_WARN` (default 70%) of the active deck's
prefixes, a `delta_as_full` warning asks whether a Delta is being uploaded as a full replacement.

The deck is named `[Carrier Trunk] MM/DD/YYYY` — e.g. `BTCL TNT 11/14/2026` (a trailing
`TRUNK` in the trunk name is dropped). The switch's deck-creation response
(`{"id":…, "name":…, "reload_pushed":…}`) is appended to `data/deck_responses.jsonl`, and
"Use LRN for billing" is always ticked. If a deck with that name already exists, Dumm-E CLI asks
whether to reuse it — it never creates a duplicate.

## 4. Scheduled assignment, worker operations and rollback

### Scheduled assignment

After a successful upload, Dumm-E CLI offers a **separate** step: *"schedule this deck for a date and
time?"*. A yes opens two pre-filled prompts:

```
▸ assignment date   › 12/08/2026      (the deck's effective date)
▸ assignment time (Bangladesh Standard Time)   › 22:00    (the current time)
```

Both are pre-filled and validated — a typo re-prompts rather than aborting the run. The time is
**local**; it is converted to the UTC instant the queue stores, and the confirmation shows both:

```text
+ scheduled deck 412 -> BTCL TNT TRUNK at 12/08/2026 22:00 (12/08/2026 16:00 UTC)
```

`--assign-date` and `--assign-time` skip the prompts for automation; **`--assign-date` on its own
still means 00:00 UTC** so an existing script keeps its meaning. `--assign-now` assigns straight
away, `--no-assign` skips the step entirely.

The job is stored in `data\dumm_e.db` and a worker assigns it when due by PATCHing the trunk's
`rate_deck_id`; the previous deck id and the raw response are kept in `data\assignments.jsonl` so
the change can be rolled back. Inspect and manage the queue with:

```powershell
python dumm_e.py --list-assignments
python dumm_e.py --cancel-assignment 3
```

**Scheduled Assignments** in the panel is where you act on a queued job. Each row offers only what
makes sense for its state:

| State | What you can do |
|---|---|
| Pending | **Change date/time** or **Cancel it** |
| Running | Wait for it to finish — it may already have changed the trunk |
| Failed | **Retry it** (re-queues with the same deck, trunk and time) or **Cancel it** |
| Done | **Roll back to deck #N** — puts the trunk back on the deck it had before |

A failed assignment also shows up in the Status panel as `Failed 2 assignment(s) need attention`
with a `[FAIL]` badge, so it cannot sit there unnoticed.

#### Rolling back a change

Every completed assignment records the trunk's previous deck at the moment it ran. Rolling back
PATCHes that id back onto the trunk — or **clears** it when the trunk had no deck before. The
reversal is stamped on the queue row and appended to `data\assignments.jsonl`.

It deliberately refuses rather than guessing, in three cases: the job never completed, the
previous deck was never recorded (a row from an older version), or someone has since re-pointed
the trunk at a different deck — overwriting that with history would be worse than doing nothing.

Run the worker manually with:

```powershell
python dumm_e.py --run-scheduled
```

Install the worker once. The command is the same everywhere; it picks the right scheduler:

```powershell
.\install.bat                 # Windows: Task Scheduler
```

```bash
./install.sh                  # Linux: continuous systemd user service (see below)
```

#### Run interval

On Linux the worker is now a **continuous service** (`dumm_e.py --worker`, ~15 s tick), so there
is no poll interval to choose there. The interval setting applies to the Windows Task Scheduler
path, where the worker wakes on a schedule you choose, in 5-minute slots:

| Slot | Task Scheduler |
|---|---|
| 5 / 10 / 15 / 20 / 30 min | `/SC MINUTE /MO n` |
| 1 hour (default) | `/SC HOURLY /MO 1` |
| 2 hours | `/SC HOURLY /MO 2` |

Change it from the panel (**Worker Settings → Set Run Interval**), or headlessly:

```powershell
python scheduler.py install --interval 15
```

The choice is saved in `data\state.json` and survives restarts. If a worker is already installed,
changing the interval reinstalls it so the change actually takes effect. Shorter intervals mean due
decks fire closer to their exact time — the default hourly is the coarsest.

#### Checking it works

Verify the worker without touching the switch (**Worker Settings → Test Worker**, or
`python dumm_e.py --test-worker`):

```text
  ▍ Worker Self-Check
  ╭─ Checks ────────────────────────────────────────────────────────────────╮
  │ Scheduler        Windows Task Scheduler (schtasks)                 [OK] │
  │ Installed        the worker is registered                          [OK] │
  │ Enabled          the scheduler will fire it                        [OK] │
  │ Survives Logout  runs only while you are logged in               [WARN] │
  │ Next Run         12/08/2026 23:00                                  [OK] │
  │ Interval         every hour                                        [OK] │
  │ Queue            0 pending, 0 running                              [OK] │
  │ Portal Login     signed in to the switch                           [OK] │
  ╰─────────────────────────────────────────────────────────────────────────╯
```

It is **read-only** — nothing is created, claimed or assigned. Each row catches a failure that is
otherwise silent: a task that is registered but disabled, a timer that dies at logout, a unit left
on the old schedule after you changed the interval, a queue database that cannot be opened, or
credentials that no longer log in. Exit code is non-zero if any check fails, so it works as a
health probe over SSH or in a monitoring script.

Remove the worker with `.\install.bat remove` / `./install.sh remove`. Check on it at any time:

```powershell
python scheduler.py status
```

```text
'Dumm-E Assignments': ran 45m ago
Next run: 2026-12-08T01:00:00
```

The control panel shows the same thing under **Worker** (`✓ ran 45m ago`, `⚠ has not run yet`,
`✗ last run failed (code 1)`, `✗ installed but disabled`), instead of a bare "installed" that stays
green even when every run is failing.

For monitoring, `python dumm_e.py --status --json` prints one JSON object (`level`, `message`,
`session_active`, `next_run`, `interval_minutes`, …) and keeps the same exit code — `0` only when
the worker is healthy.

#### Windows (optional desktop scripts)

The production deployment target is the **Linux VPS** (continuous systemd user service below).
The Windows Task Scheduler/tray scripts remain available for local desktop use; they are not
required for or verified as part of the server deployment. The Task Scheduler task is registered
**interactive only**, so the machine must stay logged in if used locally.

Closing the control panel starts a **system-tray icon**. The tray process holds a session lock,
keeps the scheduled worker eligible, and offers:

- **Open Control Panel**
- **Run Due Assignments**
- **Quit Dumm-E** — stops the tray and releases the session lock

Scheduled runs are gated by that lock: `--run-scheduled` skips with
`skipped no active TUI/tray session` when neither the panel nor the tray is alive. Closing the
tray therefore shuts the background worker down; it does not keep assigning decks.

The Task Scheduler output parser expects the **English (United States)** regional date/time
format; on another Windows locale, `--status` / `--test-worker` reports that it cannot read the
scheduler's timestamps.

#### Linux (systemd)

`install.sh` writes a **continuous user service** to `~/.config/systemd/user/`, reloads systemd
and enables it (retiring the old hourly timer if present):

```ini
# dumm-e-worker.service
[Service]
Type=simple
WorkingDirectory=/root/Dumm-E
ExecStart=/root/Dumm-E/.venv/bin/python /root/Dumm-E/dumm_e.py --worker
Restart=on-failure
RestartSec=5
```

The worker ticks about every 15 s (`WORKER_TICK_SECONDS`), assigns due decks, executes queued
dashboard commands, and writes `worker_heartbeat` into the database for the dashboard's status
pill. A *user* service stops at logout unless lingering is on, so enable it once on a server:

```bash
loginctl enable-linger "$USER"
```

The TUI/tray session-lock gate is **Windows-only** — this service runs unattended without a tray.

Live logs:

```bash
journalctl --user -u dumm-e-worker -f
tail -f logs/worker.log
```

The worker logs one timestamped line only when something happened:

```text
2026-12-09 04:00:02  ran  1 assigned
2026-12-09 05:00:01  ran  2 command(s) (1 failed)
```

Structured worker logs are JSONL in `logs/worker.jsonl` (one object per line with `ts`, `level`,
`event`, and `job_id` where relevant; `/system` shows the latest 20). Web/security events are
JSONL in `logs/web.jsonl` (logins, throttles, CSRF rejections, mutations and 4xx/5xx responses
with `request_id`, actor, trusted client IP, path, status and latency; unhandled 500s carry a
redacted traceback against the same request ID shown on the error page). Append-only
administrative audit records (task deletions/discards, learning-profile/alias changes) live in
`data/admin_audit.jsonl`, so they survive row deletion; `/audit?view=admin` filters them and
downloads `admin-audit.csv`, `/system` shows the latest security events, and both JSONL logs
rotate to `.1` at their configured max size. JSONL log/audit files are created owner-only
(`0600`); rotate the systemd-appended `worker.log`/`web.log`/`backup.log` with
`deploy/logrotate-dumm-e`. Every failure/rollback, portal-health alert and successful rate-deck
activation (`deck_activated`, including the deck, trunk and previous deck) can notify one
configured channel (`NOTIFY_CHANNEL` = `slack` / `discord` / `webhook` / `telegram` / `email` or
`none`; see `.env.example`). The email channel uses stdlib SMTP: `NOTIFY_SMTP_HOST`,
`NOTIFY_SMTP_PORT` (587), `NOTIFY_SMTP_SECURITY` (`starttls` default / `ssl` for 465 / `none`),
optional `NOTIFY_SMTP_USER` + `NOTIFY_SMTP_PASSWORD`, `NOTIFY_EMAIL_FROM` (defaults to the SMTP
user), comma-separated `NOTIFY_EMAIL_TO`, and `NOTIFY_EMAIL_SUBJECT_PREFIX`; configured secrets
are redacted from subjects, bodies and errors. Notifications are recorded in the SQLite
`notifications` outbox before sending: the first attempt is immediate, and transient failures retry
with exponential backoff (`NOTIFY_MAX_ATTEMPTS` 6, `NOTIFY_RETRY_BASE_SECONDS` 60,
`NOTIFY_RETRY_MAX_SECONDS` 3600, `NOTIFY_FLUSH_LIMIT` 10, `NOTIFY_STALE_SENDING_SECONDS` 300)
through a background worker dispatcher; old sent/failed rows are pruned after
`NOTIFY_RETENTION_DAYS` (default 30, 0 disables), stored message/detail text is redacted, repeated
`worker_error` alerts are deduplicated for 15 minutes, and Settings shows pending/sent/failed
counts plus the last error. Email recipients and the From/subject-prefix overrides can also be
managed in **Settings → Email notifications**: until **Start managing recipients** is clicked the
list comes from `.env NOTIFY_EMAIL_TO`; importing seeds SQLite (`email_recipients`, migration
`012_email_recipients.sql`) and from then on the database list is authoritative (add, edit,
enable/disable, delete, up to 50 recipients; an empty active list fails clearly instead of
silently falling back). A **Send test email** button verifies delivery; blank sender/prefix
fields fall back to `.env`. Changes apply at delivery time (including queued retries), are
audited in `admin_audit.jsonl`, and SMTP credentials remain read-only in `.env`. Portal API
health failures (`portal_api_broken`, `portal_api_urgent`) and recovery
(`portal_api_recovered`) use the same email recipients through the outbox. A pending assignment
missed by more than `ASSIGN_MAX_LATENESS_HOURS` (default 24h) is marked failed for review instead
of firing late.
Rate-diff reads prefer the switch's async CSV export (`POST rate-decks/{id}/rates/export`, poll
`GET jobs/{id}`, download `GET jobs/{id}/file`) — one export instead of hundreds of paged GETs —
and fall back to 500-row pages paced under the portal's 120 requests/min limit if export is
unavailable. Fetched rows are cached on disk under `data/diff_cache` (`DIFF_CACHE_SECONDS`,
default 24h, validated against the deck metadata signature + `rate_count`), diffs run in a
background worker thread with live progress shown on the job and Diff tabs, and transient
unavailable diffs retry automatically after `DIFF_RETRY_SECONDS`
(up to `DIFF_RETRY_ATTEMPTS`); when retries are exhausted, the Diff tab's **Retry diff** button
resets it without reconverting. Confirmation-only edits on Understood — or confirming an unchanged
mapping on a ready job — keep the preview and diff instead of re-queueing. The worker reuses one
portal session across ticks (re-login on 401) and retries a throttled 429 sign-in with bounded
backoff (`PORTAL_LOGIN_ATTEMPTS`, `PORTAL_LOGIN_BACKOFF_SECONDS`, `PORTAL_LOGIN_MAX_WAIT_SECONDS`).
Other retry-safe portal calls (GET/PATCH/DELETE) retry `429` with `Retry-After`/bounded backoff
(`PORTAL_THROTTLE_BACKOFF_SECONDS`, `PORTAL_THROTTLE_MAX_WAIT_SECONDS`). The active-deck cache
validates deck metadata (signature) as well as row count, and a newly uploaded deck's rows are
pre-warmed from its converted CSV(s) at publish time so the first diff after activation is fast.
On worker startup any queued/running conversion/diff progress marks are cleared and previously
running commands are reclaimed for the next tick.

Nightly backups use SQLite's online backup API. Install the example user timer and test a restore:

```bash
# copy deploy/dumm-e-backup.{service,timer} into ~/.config/systemd/user (adjust paths), then:
systemctl --user daemon-reload
systemctl --user enable --now dumm-e-backup.timer   # 03:00 UTC daily, keep BACKUP_KEEP=14

.venv/bin/python dumm_e.py --backup-db              # writes data/backups/dumm_e-YYYYMMDD-HHMMSS.db
.venv/bin/python dumm_e.py --verify-backup data/backups/<file>.db

# Restore: stop the writers first, keep the pre-restore safety copy, then restart.
# The command refuses if a recent worker heartbeat or the local web port is still active;
# pass --force only once you are certain the services are stopped.
systemctl --user stop dumm-e-web.service dumm-e-worker.service
.venv/bin/python dumm_e.py --restore-db data/backups/<file>.db --yes
systemctl --user start dumm-e-worker.service dumm-e-web.service

# Cleanup/retention:
.venv/bin/python dumm_e.py --cleanup-archive          # dry-run: old unreferenced archive files
.venv/bin/python dumm_e.py --cleanup-archive --yes    # delete those files (referenced kept)
.venv/bin/python dumm_e.py --prune-decks              # dry-run: keep assigned + newest 4/trunk
.venv/bin/python dumm_e.py --prune-decks --yes        # delete older Dumm-E decks + local files

# Performance profiling:
.venv/bin/python dumm_e.py --timing-report            # grouped timing summary (see §10)
```

Old unreferenced files under `data/archive/` older than `ARCHIVE_RETENTION_DAYS` (180) are
listed by `--cleanup-archive` and deleted only with `--yes`; files referenced by any job are
never touched. **`--prune-decks`** applies deck retention across both switchportal and local
archives: it only considers decks Dumm-E recorded creating, keeps every currently assigned deck,
any deck referenced by a scheduled/pending or non-terminal job, plus the newest
`DECK_KEEP_PER_TRUNK` (4) Dumm-E decks per trunk; dry-run lists candidates and `--yes` deletes.
Unmapped/ambiguous decks are skipped, never guessed. Local archive pruning deletes only files
under `data/archive/` for older unprotected jobs and logs `files_pruned`. `pre-restore-*.db`
safety copies are rotated to `PRE_RESTORE_KEEP` (5). The worker rotates `logs/worker.jsonl` to
`.1` at `WORKER_LOG_MAX_BYTES` (5 MB); use `deploy/logrotate-dumm-e` for the systemd-appended
`worker.log`/`web.log`/`backup.log`. Received uploads convert in a background worker thread (job
page shows “Converting deck — file X of Y”), so scheduled activations and commands are not
blocked by large conversions.

**Performance profiling:** timing telemetry records each portal request (normalized endpoint),
conversion stages (`read_clean`, `map_to_template`, `validate_write`), diff stages
(`converted_read`, `fetch_active_deck`, `compare`, `save_diff_rows`), publish upload/verify and
dispatcher queue waits to `logs/timings.jsonl`. View the top operations on `/system` or run
`python dumm_e.py --timing-report`. Set `TIMING_ENABLED=0` to disable; see
[§10, Performance profiling](#10-performance-profiling) for the current baseline and optimization notes.

If the host has no systemd at all, `install.sh` says so instead of failing obscurely, and you can
run the one-shot worker from cron:

```
0 * * * * cd /root/Dumm-E && .venv/bin/python dumm_e.py --run-scheduled >> logs/scheduler.log 2>&1
```

## 5. Dashboard web shell, operator guide and deployment

### Dashboard web shell

The dashboard was redesigned from the `design/` mockups (2026-12-21) around a quiet sidebar
workspace shell and the operator's daily flow: **Dashboard** (`/dashboard`), **Upload a Deck**
(`/upload`), **Schedule** (`/schedule`), and **Settings** (`/system`). The Dashboard shows three
live summary cards (needs attention, ready for review, scheduled/active), compact search/status/
trunk/sort filters, a task table, empty/loading/worker-offline states, and worker status with last
seen time in the sidebar. The task workspace keeps Inputs, Mapping (when relevant), Review and
Schedule / Active steps with a redesigned Review page that embeds validation findings, the coverage
warning, the compact rate diff, and an Approve deck sidebar with a two-step immediate-activation
confirmation. Upload, Schedule (including a change-schedule dialog), Settings, Inputs, Mapping,
task Schedule/Rollback/Delete, and Login all use the shared design tokens, status chips, cards,
dialogs and mobile breakpoints from `design/`.

The colour theme is **Slate & Teal**: teal accent `#0f766e`, slate canvas `#f1f5f9`,
white surfaces, `#e8eef5` sidebar, `#0f172a` text, `#64748b` muted text, `#d8e1eb` borders and
soft slate shadows, with matching dark tokens (`#0b1220` canvas, `#111a2b` surfaces,
`#1a2638` inset, `#0f1728` sidebar, `#243044` borders, `#e6edf7` text, `#94a3b8` muted,
`#0c847b` accent and `#2dd4bf` info). Dark accent keeps white button text at AA contrast while
staying visible on dark surfaces. Static CSS/JS URLs carry a file-mtime cache-buster so palette
updates appear without stale browser caches.

The dashboard serves `/login`, `/system` (Settings: Portal & Trunks; System Health with memory
and disk; Portal API health showing failing checks first with a collapsible all-checks table;
Remembered Mappings capped to the 3 most recent; a collapsible Dashboard password form; and
collapsible System & Diagnostics tiles plus Advanced diagnostics with CPU/host health, runtime,
logs and timing), `/dashboard` (compact summary chips, filterable, attention-ordered,
HTMX-polled **Rate Activation Task** list with search/status visible and trunk/sort under
"More filters"; `/queue` still resolves),
`/upload` ("Upload a Deck": CSV/XLSX/ZIP, archived under `data/archive/`, duplicate SHA-256 prompt),
`/trunks` (+ Sync now), and `/jobs/{id}` with a workflow breadcrumb
**Dashboard › Task #N › Inputs › Mapping › Review › Schedule** (each step is its own always-visible
page, with a locked explanation when not applicable) plus secondary reference tabs **Preview**
(findings + streamed paginated rows), **Diff** (rate diff against the switch's active deck: cards,
Full-vs-Delta banner, filter/sort/search/paginated rows, CSV download), **Files** (authenticated
downloads) and **History**. Inputs holds extracted fields with provenance + edit/confirm;
Mapping is the column editor (live transformed preview; remembered column names are global across
all trunks/carriers while rate-scale/currency transforms stay carrier-scoped); Review is the
Approve/Reject panel (deck type, warning acknowledgements, summary sentence, server-side approval
rules); Schedule uses UTC date/time with live echo, replace/cancel; Rollback uses typed `ROLLBACK`
confirmation. Tasks in safe local states can be deleted (confirmation page, never touches a switch
deck), and individual source files can be removed from editable tasks. `/learning` manages learned
global column aliases, header profiles and carrier/domain-scoped trunk aliases with
enable/disable + keep/disable review prompts (aliases are currently informational — uploads pick
their trunk explicitly); `/audit` filters the task event log and has an **Admin audit** view
(`/audit?view=admin`) for deletions/discards/learning changes with CSV export, plus a **Security
events** view (`/audit?view=security`) with filters and CSV export; `/system` shows the latest
worker commands, structured worker events and recent security events with links to those audit
views. The nightly backup service runs `--backup-db` then `--verify-latest-backup` and notifies on
failure. The worker converts/validates new uploads (including learned mappings), computes the diff,
creates/uploads/verifies approved decks (LRN on), activates due schedules with read-back
verification, discards unactivated decks safely, and executes rollbacks; discard-pending task
pages poll and return to the dashboard with a discarded notice once the worker removes the task.
It runs as its own process on `127.0.0.1` behind nginx/TLS. Deploy/restart with `./deploy.sh`
(restarts `dumm-e-web` and `dumm-e-worker`, waits for `/healthz`, and runs `--status`); the example
systemd units in `deploy/` target `/root/Dumm-E` with `UMask=0077`, and the nginx template sets
HSTS. After deployment, `python dumm_e.py --self-test` runs a scratch deck create → upload → verify →
activate → restore previous deck → delete cycle on **BTCL TNT TRUNK only** (refusing any other
trunk) and cleans up after itself; nightly backup writes the DB snapshot plus a
`dumm_e-audit-*.tar.gz` archive of the JSONL audit/operations logs (rotated `.1..N` segments) and
verifies the newest backup.

#### Operator guide (upload → approve → schedule → rollback)

1. **Upload a Deck** — choose a synced trunk and CSV/XLSX/ZIP file(s) on `/upload`. Billing cycle is
   prefilled with `12/6` and updates to the chosen trunk's active-deck billing cycle when known
   (synced locally); a date in the filename is prefilled as a hint (`filename_hint`) and processing
   stops if the file contains a different date (and adds a `filename_date_unconfirmed` warning
   requiring acknowledgement when the file has no date column). Duplicate SHA-256 uploads ask for
   confirmation; files archive under `data/archive/`.
2. **Check Inputs / Preview / Diff** — the worker converts + validates, extracts fields with
   provenance, and diffs the rates against the switch's active deck.
3. **Review & approve** — on a `ready_for_review` job choose Full or Delta, tick every warning
   acknowledgement (and the Full-vs-Delta acknowledgement when shown), and Approve. A filename-date
   hint with no date column in the file adds a `filename_date_unconfirmed` warning that must be
   verified/acknowledged (or corrected on Inputs and reprocessed). Rejection
   requires a reason. The worker creates the deck (LRN billing on), uploads the CSV(s), verifies
   imported rows and switch deck count (`uploaded`). A second button, **Approve & publish + activate
   immediately**, does the same and activates the deck on the trunk in the same worker run (with
   read-back, previous-deck snapshot and rollback); for that path the uploaded rows keep the
   `effective_date` header but leave the value blank in every row, while the deck name keeps the
   job's effective date. Immediate approval is refused if another activation is pending on the
   trunk.
4. **Schedule** — on an uploaded job enter UTC date/time (at least 2 minutes ahead; minimum lead is
   enforced), tick Replace existing schedule if another pending job exists on the trunk, and
   schedule. The worker activates it, reads the trunk back, records `previous_deck_id`, and moves
   the job to `active`.
5. **Rollback** — on an `active` job enter a reason and type `ROLLBACK`. The worker restores the
   previous deck with read-back verification and moves the job to `rolled_back`. It then deletes
   the rolled-back deck only when Dumm-E created it and no trunk (outbound or inbound) still
   references it; if the deck is still used or deletion fails, rollback still succeeds and the
   kept deck plus reason is recorded in the job event, audit, notification and task page. Rejected/
   rolled back jobs prompt Keep or Disable on any learned mapping they created.

Uploads convert and diffs compute in background threads; task pages refresh when the worker moves
a task to a new status, lock edit forms once a task is no longer editable, show success notices
after saves/actions, preserve form choices after validation errors, and guard against duplicate
submits by disabling buttons while a request is in flight. A thin top progress bar appears for
user-initiated requests (background polls are excluded) and the header shows a live **worker
activity pill** updated every 3s (`Converting job #…`, `Computing diff for job #…`,
`Command sync_trunks (running)`, `Publishing…`, idle or Worker down). In-progress work uses native
`<progress>` bars inside the status panel and the dashboard marks in-progress rows
`Processing…`/`Publishing…`. The dashboard defaults to newest-first chronological order, with
Oldest first and Needs attention first available in the Sort selector. Polling stops once a task
is stable, pauses while you are editing or the tab is hidden, and updates status/action panels
without reloading the page. Task pages show the current primary action above the secondary tabs,
keep task details collapsed at the bottom, and collapse the optional edit form on
ready-for-review tasks so Approve is the clear primary action.

Uploads accept CSV, XLSX and ZIP. ZIP archives are expanded recursively — every CSV/XLSX file in
every subfolder becomes a separate source file on the Inputs page; non-deck files and macOS
`__MACOSX` debris are ignored. Tick **Merge all source files** on Upload or Inputs to combine
multiple files (across a ZIP, multiple ZIPs, or loose files) into one converted deck; leave it
unticked to convert each file separately. Uploads are input-first: the Upload form collects
trunk, optional effective date, optional billing cycle and files, then creates a `received` task
and **conversion starts automatically** (the submitted billing cycle counts as confirmed). A
duplicate-file warning stages the files under a short-lived token so **Upload anyway** confirms
without re-selecting them. Processing is idempotent: a received job converts once, and later
Inputs/Mapping saves only mark preview/diff stale without auto-replaying the same file — an
explicit **Reprocess deck** click is required after input edits and approval stays locked until
then. The workflow has four user-facing steps — **Upload → Review → Publish → Activate** — with
Mapping available inline from Review when needed and Rollback on the active task. `/jobs/{id}`
opens the current actionable step (Review, Publish/Schedule or Inputs). Review embeds an editable
Deck details panel, conditional mapping link, findings, compact rate diff and the approval form
(only when nothing blocks it) with the activation choice included: **Schedule activation** (UTC
date/time, replacement warning for a pending trunk schedule), **Publish only**, or **Approve,
Publish & Activate Immediately**. The publisher creates/uploads/verifies the deck and, for a
scheduled approval, creates the pending assignment automatically once verified (a planned time
that passes during publishing is never fired late — the task waits as Awaiting schedule).
Failures are stage-aware: publish failures can **Retry publish** without reconverting or
re-approving; permanent activation failures mark the task failed with a **Reschedule activation**
action that reuses the verified uploaded deck. Tasks in safe local states
(`draft`, `needs_input`, `ready_for_review`, `failed`, `rolled_back`) can be deleted from the
dashboard/task page via a confirmation page — switch decks are never deleted there — and a source
file can be removed from an editable task on its Inputs page. **Uploaded / scheduled tasks** have
a **Discard task** action on the task header, Inputs page and Schedule page: it cancels any
pending activation, queues a worker command to delete the unactivated switch deck (only when
Dumm-E created it — tracked in the SQLite deck-ownership ledger with operations-log fallback/backfill
— and no trunk references it; if the switch delete fails the task stays for retry and the page
refreshes with the failure message) and then removes the local task and files, showing a pending
note while the worker runs. The Review page reloads when a
pending diff finishes; the Schedule page has a Refresh status link, and schedule actions return
to that page.

![Dashboard](docs/screenshots/queue.png)
![Review task workspace](docs/screenshots/job.png)
![Schedule page](docs/screenshots/schedule.png)
![Upload a Deck page](docs/screenshots/upload.png)
![Learning page](docs/screenshots/learning.png)
![Settings page with diagnostics](docs/screenshots/system.png)
![Mobile dashboard (390px)](docs/screenshots/mobile-queue.png)
![Mobile Review task (390px)](docs/screenshots/mobile-job.png)
![Dark mode Settings page](docs/screenshots/system-dark.png)

> Captured from the live 3.14.1 deployment on 2026-12-21. Screens use real synced trunks and
> task data; the Review screenshot was captured from the BTCL TNT local task before cleanup.

Accessibility and page-weight checks are recorded in
[§11, Accessibility, mobile and page weight](#11-accessibility-mobile-and-page-weight).

#### Web dashboard setup

1. Add to `.env` (never commit):
   ```bash
   WEB_USERNAME="admin"
   WEB_PASSWORD_HASH="$(python dumm_e.py --hash-password)"   # prompts twice; prints the line
   WEB_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
   WEB_COOKIE_SECURE="1"
   ```
   Once signed in, the password can be changed from **Settings → Dashboard password** (current
   password verified, minimum 12 characters; the new scrypt hash is stored in SQLite, `.env`
   remains untouched as the fallback, and other signed-in sessions are invalidated).
   `--hash-password` remains available for the `.env` fallback.
2. Install the web unit (`deploy/dumm-e-web.service` is a template — adjust the path):
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now dumm-e-web.service
   ```
3. nginx vhost + TLS (`deploy/nginx-dumm-e.conf` proxies to `127.0.0.1:8000`):
   ```bash
   cp deploy/nginx-dumm-e.conf /etc/nginx/sites-available/dumm-e
   ln -s /etc/nginx/sites-available/dumm-e /etc/nginx/sites-enabled/dumm-e
   nginx -t && systemctl reload nginx
   certbot --nginx -d dumm-e.autovoiceintegration.com
   ```
4. Verify: `curl -fsS https://dumm-e.autovoiceintegration.com/healthz` → `{"status":"ok"}`;
   open the domain, sign in, and check `/system` shows `Worker OK`.



## 6. Safety guarantees

- **Nothing is uploaded for an invalid deck** — a validation error stops the run before anything is
  created or uploaded.
- **The import is verified, not assumed** — the publish step compares the row count we wrote against
  what the switch says it imported. A switch that silently drops rows reports "success", so a short
  import fails the run, keeps the deck (it is not empty, and deleting it would destroy the evidence),
  and leaves the inbox originals in place for a re-run.
- **The reload is checked too** — the switch separately reports whether it pushed a reload. An
  explicit `false` prints `the switch did not push a reload … the change may not be live yet` on
  both deck creation and assignment. It does not fail the run (the change *is* stored, and a re-run
  would duplicate the deck), but it is never silent.
- **The new deck is diffed against the live one** — before upload, the converted rates are compared
  with the deck the trunk is currently assigned: new/removed/changed prefixes, rate moves and the
  coverage ratio. A deck covering less than 70% of the active one warns that a Delta may be replacing
  a full deck. Read-only and advisory; never blocks a valid upload.
- **The assignment is read back, not assumed** — after PATCHing a trunk the worker reads it back and
  requires it to point at the intended deck; after a rollback it requires the restored deck. A silent
  no-op on the switch fails the job instead of being reported as success.
- **A crash cannot make a second deck** — a `pending` create intent is written to
  `data/operations.jsonl` before the create call; a re-run that finds it plus a deck of that name
  resumes the existing deck instead of creating another.
- **Formula-injection cells are rejected** — a cell starting with `=`, `+`, `-` or `@` that is not a
  number is a validation error, so a spreadsheet cannot execute uploaded content.
- **Ambiguous files stop and ask** — a zip holding several CSVs, or a workbook with several sheets,
  is a question the file cannot answer. Interactively you pick; non-interactively the run stops and
  names every candidate instead of uploading whichever came first.
- **You see the actual rows first** — the run summary prints the first five converted rows (prefix,
  destination, rates, init/increment) exactly as they will be uploaded, not just a row count.
- **Never a duplicate deck** — an existing deck with the same name is found, and you choose reuse or
  abort.
- **Warnings are shown, not hidden** — unusual prefixes, a per-minute rate above `MAX_RATE_WARN` (default `0.50`, usually a typo), big rate moves and a past effective date are reported in the run log. A past date is easy to miss and a frequent cause of a deck that never takes effect, so an interactive run asks before uploading it; non-interactive runs proceed and log the warning.
- **One deck per run** — the deck name carries the trunk and the effective date, so a re-run on the
  same date finds the existing deck instead of creating a second one.
- **No empty decks left behind** — if the upload fails, a deck created in that run is deleted again;
  a deck you chose to reuse is never touched.
- **Warnings must be confirmed** — if the converted deck has warnings, an interactive run asks
  before uploading; non-interactive runs continue and log the warning.
- **Originals are archived** — after a successful upload, files from `inbox\` move to
  `inbox\processed\`, so the next run does not re-process them.
- **Assignment is a separate, explicit step** — it never runs automatically on upload. The worker
  verifies the deck is enabled and has rates, skips a trunk that already points at it, retries failed
  PATCHes up to three times, and keeps the previous deck id for rollback. Only one job can run per
  trunk at a time, the same deck cannot be queued twice on one trunk, and a running job cannot be
  cancelled or rescheduled underneath the worker.
- **A completed assignment can be reversed** — **Scheduled Assignments → Roll back** puts the trunk
  on the deck it had before, or clears it if it had none. It refuses if anything changed since.
- **Errors are readable** — a rejected login or a failed portal call prints a one-line message, not a
  traceback.

## 7. Terminal output

A run opens with a banner, then reads top to bottom: what it found, which trunk, the run summary
with every check, then the deck creation and per-file uploads ending in a single `Result` line.

```
  ╭─ ◆ Dumm-E CLI ──────────────╮
  │ carrier rate deck converter │
  ╰─────────────────────────────╯

  ▍ Run summary
  ────────────────────────────────────────────────────────────
  Trunk        BTCL TNT TRUNK  · BTCL
  Deck name    BTCL TNT 11/14/2026
  Effective    2026-11-14
  LRN billing  ✓ on
  Files        2 converted
    • ANI_10_28_2026_rates.converted.csv
    • BLC_Platinum_Plus.converted.csv
  Rows         468,120 (merged)
  Checks       ✓ passed
```

Colour is a convenience, never the only signal — every status also has a glyph (`✓` ok, `⚠` warning,
`✗` error). It switches off automatically when the output is piped or redirected, when `NO_COLOR` is
set, or when the terminal cannot render the box-drawing characters (it falls back to ASCII). Set
`DUMME_PLAIN=1` to force plain output. An upload job that takes a while shows a spinner so the window
never looks frozen.

## 8. Architecture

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

### Modules

| Module | Responsibility |
|---|---|
| `config.py` | `.env` credentials, paths (`inbox/`, `inbox/converted/`, `data/deck_responses.jsonl`), conversion defaults (12/6, ISO dates, country code). |
| `ui.py` | The only module that decides how things look. One shared box width (`PANEL_WIDTH`, clamped to the terminal) so the banner, Status and Options line up: `box_top` / `box_row` / `box_bottom` / `boxed`, `split_content` for a left/right row, `highlight` for the full-width selection bar, and `badge` (`[OK]` / `[WARN]` / `[FAIL]`, always a word plus colour). `clear()` + `pause()` repaint the panel per refresh while keeping output readable — both are no-ops without a live TTY, so piped logs never receive `\033[2J` and a piped `--menu` never blocks. Plus the wordmark banner, accent-bar headings, aligned fields, `table()`, status glyphs, `clip_visible` (ANSI-aware trim so a row never bursts a box), ASCII fallback, colour, and the spinner. |
| `dates.py` | Carrier date parsing (`DATE_FORMATS`, `to_date`, `to_iso`, `format_carrier_date`) plus the clock-time helpers the assignment prompt needs: `require_time` (`22:00` / `10:00 PM`), `to_local_instant` (local pick → the queue's UTC instant, converted exactly once), `display_local` (renders both a stored UTC instant and schtasks' naive local time without double-shifting), `display_utc`, `utc_midnight`. |
| `cleaner.py` | `read_clean(path, pick=...)` → DataFrame of strings. Handles zip, xlsx, UTF-8 BOM, UTF-16, `cp1252`, `#` comment lines (including a header written as a `#` line), blank `,,,` rows, Excel numeric cells (`1201200.0` → `1201200`). Rejects rows with extra non-empty fields. **Ambiguity is settled, not guessed:** several CSVs in a zip or several sheets in a workbook go through the `pick` callback (the human, via the same picker as the trunk menu); with no callback it raises `UnknownLayout` naming every candidate. A single candidate never prompts. Legacy `.xls` is deliberately **not** accepted: it needs `xlrd`, which is not a dependency, so it is refused at the door with a clear message instead of failing inside pandas. |
| `mapper.py` | Alias table → template. `to_template` is a thin assembly of `_indeterminate_max`, `_default_when_blank`, `_format_dates` and `normalize_prefix` (bare 6-digit NPANXX get `1` prepended). Rates stay exact text; `Decimal` is only used to compare. |
| `validator.py` | `validate` runs one `_check_*` function per rule and collects `Issue`s: `_check_shape` (header, required columns, empty deck — fatal, so it short-circuits), then prefixes, rates, high-rate, int fields, connect fee, grace time, formula injection and effective date. Errors block upload; warnings are reported. 17 issue codes (12 errors, 5 warnings). |
| `domain.py` | The vocabulary the rest shares: `Conversion`, `UnknownLayout`, `MissingInput`, `build_deck_name`, `parse_billing_cycle`, `needs_billing_cycle`. No I/O. |
| `diff.py` | `compare_files` / `delta_warning` — the rate diff between the converted CSV(s) and the deck currently assigned to the trunk (invariant I4). Counts new/removed/changed prefixes and up/down rate cells, keeps the largest moves as `Decimal`, and warns (`delta_as_full`) when the new deck covers less than `PREFIX_COUNT_FULL_WARN` of the active one. Pure and offline; the caller supplies the active rows. |
| `operations.py` | Append-only intent log (`data/operations.jsonl`). A `pending` `create_deck` line written before the create call, and read back by `publish`, is what stops a crashed run from creating a second deck (invariant I5). |
| `db.py` | Dashboard SQLite store: connects to the shared `data/dumm_e.db` (WAL, FK on, busy_timeout first), applies numbered `migrations/*.sql` tracked in `schema_migrations` once per DB file per process, coexists with `assignments.py`'s PRAGMA user_version. Pending migrations run atomically under one `BEGIN IMMEDIATE` transaction (concurrent web/worker startups serialize and re-read applied versions), and `ADD COLUMN` steps are skipped when the column already exists so a partially-migrated DB still starts. |
| `jobs.py` | Job state machine: `ALLOWED_TRANSITIONS` table (including `draft`), `create_job`, `transition` (transactional update + `job_events` audit row), `inputs_hash`/`reprocess_needed`, files and event helpers. |
| `commands.py` | Web→worker command queue (`pending`→`running`→`done`/`failed`): atomic `claim_next`, `finish`, `reclaim_stale`. |
| `health.py` | Worker heartbeat in `settings` (`write_heartbeat`/`heartbeat`), `worker_state` thresholds (ok <120 s, warn <300 s, fail), `background_activity` for the header activity pill (also supplies worker badge state in one query), and `system_info` for the Settings page: app diagnostics plus host CPU count/load average + load %, RAM/swap usage, data-directory disk usage, uptime, hostname, platform/architecture and Python version (Linux `/proc`; degrades to Unavailable elsewhere). |
| `daemon.py` | Continuous worker loop (`tick`, `run_forever`): heartbeat, received jobs (`job_runner`, background `ConversionDispatcher` with `job_progress`), rate diffs (`diff_runner`, background `DiffDispatcher` thread with `diff_progress`), approved jobs (`job_publisher`), due assignments via `worker.run_due`, command execution (`sync_trunks`, `rollback`), persistent `PortalSession` reuse (main loop + diff thread). Also schedules the read-only portal contract canary on startup/interval and pre-activation windows, emits `portal_health` worker events, and pauses mutating portal work while health is `broken`. |
| `retention.py` | Conservative archive cleanup: plans/deletes old unreferenced files and older per-trunk local deck jobs under `ARCHIVE_DIR` (protected statuses + newest N kept), prunes empty dirs. Files still referenced by any other job (e.g. deduplicated archive copies) are never pruned; applying a reviewed plan re-checks current job status and references before each unlink. |
| `deck_retention.py` | Dumm-E-owned switch deck retention: ledger + job ownership mapping, assigned/scheduled/protected rules, newest N per trunk, dry-run plan and guarded apply that re-checks live assignments and pending/scheduled job references before each delete. |
| `timing.py` | JSONL timing telemetry (size-rotated) + `timed()` context manager + `summarize()` for `/system` and `--timing-report`. |
| `diff_runner.py` | Rate diff vs active deck (portal export-first fetch with paced 500-row fallback), gzip disk row cache (`data/diff_cache`, 24h, metadata-signature + rate-count validated), converted-deck cache pre-warm, progress callbacks, stale-result guard. |
| `directory.py` | `sync_trunks(portal)` upserts carriers/trunks into the DB and records each trunk's active-deck `billing_cycle` as a local prefill hint; `list_trunks` reads them. |
| `uploads.py` | Web upload staging/validation/archiving: CSV/XLSX whitelist, streaming SHA-256 with size cap, `ARCHIVE_DIR/<yyyy>/<mm>/<sha16>_<safe-name>`, duplicate lookup on non-failed jobs. |
| `job_runner.py` | Worker-side processing of `received` jobs: read/convert/validate original files with the CLI modules, resolve date/cycle, write converted CSV(s) to archive, store findings + provenance in the DB, transition to `ready_for_review`/`needs_input`. Consults job mapping → active carrier-scoped header profile (with transforms) → global learned profile/column aliases (column map only, transforms ignored) → built-in aliases; a `filename_hint` date that disagrees with the file's date raises `NeedsInput`. |
| `learning.py` | Learned mappings (D6): normalized header fingerprint, carrier-scoped `header_profile` (keeps transforms), global `global_column_alias` shared across all trunks/carriers (column names only), global profile reuse across carriers, scoped `trunk_alias` save/find/toggle/list (never global), and "review needed" flags for failed/rolled-back source jobs. |
| `deck_ownership.py` | Durable SQLite ledger (`owned_decks`) of switch decks created/resumed by Dumm-E, with operations-log fallback and startup backfill; rollback/discard/retention check it before deleting and forget deleted decks. |
| `self_test.py` | `--self-test`: scratch deck create → upload/verify → activate/read-back → restore previous/read-back → delete, restricted to exactly one `BTCL TNT TRUNK`; cleanup restores the trunk and deletes the deck where safe. |
| `migrations/001_init.sql` … `012_email_recipients.sql` | Dashboard store, learning (`002`/`003`), input gate (`004`), merge choice (`005`), global aliases (`006`), immediate activation (`007`), the durable `owned_decks` ledger (`008`), per-endpoint portal API contract health (`009`), the notification delivery outbox (`010`), approval-time activation plans / failure stages (`011`) and dashboard-managed email recipients (`012`). |
| `backup.py` | SQLite online backup (single-file snapshot, integrity+schema validation, rotation), verified restore with pre-restore safety-copy rotation, live writer/web-port guard (`--force` override), and sidecar cleanup. |
| `notify.py` | Best-effort failure/rollback/portal-health/deck-activated notifications with dashboard-managed email recipients/sender/subject options for Slack, Discord, generic webhook, Telegram and SMTP email (`NOTIFY_CHANNEL=email`; STARTTLS/SSL/plain, optional login, multiple recipients), backed by a durable SQLite outbox with exponential-backoff retries, stale-send reclaim, dedupe cooldowns and a background worker dispatcher; secrets are redacted from errors, subjects and bodies. |
| `worker_log.py` | Structured JSONL worker event log (`logs/worker.jsonl`) with `job_id`, size-based rotation to `.1`, plus `tail()` used by `/system`. |
| `web_log.py` | Structured web/security JSONL (`logs/web.jsonl`, rotate to `.1`): request-metadata helpers, secret redaction, bounded traceback formatting, login/CSRF/mutation/error events keyed by `request_id`. |
| `admin_audit.py` | Append-only admin audit JSONL (`data/admin_audit.jsonl`): task deletions, source-file removal and learning-profile/alias mutations that must survive row deletion. |
| `approvals.py` | Approval checklist shared by the Approve panel and POST handler (errors, warnings, deck type, billing confirmation, readable diff, Full-vs-Delta acknowledgement, date/trunk, converted rows) and deck-name helper. |
| `job_publisher.py` | Worker-side publishing of `approved` jobs: job-scoped create-deck intent, reuse/collision/name checks, `lrn_billing=True`, upload converted CSV(s), verify imported + switch deck row counts, pre-warm new-deck diff cache, resume-safe; transitions to `scheduled` (approval-time planned activation), `uploaded` (publish only / planned time passed), `needs_input`/`failed` with audit and stage-aware retry. For `activate_now` jobs it blanks every uploaded row's `effective_date` value (header and deck-name date kept) and immediately schedules/activates the deck through the assignment worker. Classified contract failures are recorded on the portal health page and included in the failure reason. |
| `preview.py` | Streamed CSV paging (`read_page`) with an optional total hint so large decks are never loaded whole. |
| `csvsafe.py` | Shared formula-injection guard (`safe_cell`, `sanitize_csv_text`) used by exports, file downloads and `diff.csv`. |
| `webapp/` | FastAPI dashboard shell: `app.py` (middleware order security→session→request-log→auth, request IDs, error pages, Jinja `utc`/`bytesize` filters), `security.py` (scrypt, throttle, CSRF, CSP, DB-backed password override + change throttle), `deps.py` (CSRF dependency + rejection log, template render, worker + portal-health summary context), routes: `auth` (`/login`, `/logout` + security events), `system` (`/healthz`, `/`, `/system` with the System Health card, Portal API health card, Dashboard password card/banner and `POST /system/password`), `queue` (`/dashboard` + `/queue` alias, partial rows, contextual scheduled/active/failure hints), `schedule` (`/schedule` Scheduled / Awaiting schedule / History tabs and one change-schedule dialog), `upload` (`/upload` auto-start + duplicate-confirm token), `trunks` (`/trunks`, `/trunks/sync`), `jobs` (`/jobs/{id}` current-step dispatch, `/understood`, `/review`, `/mapping`, `/schedule`, preview/diff/files/history partials, `/delete` confirm page, `/discard`, file remove, retry/retry-publish/approve/reject/schedule/rollback), `learning` (`/learning`, profile/global-alias/alias toggle + keep, `/learning/aliases`), `audit` (`/audit`), Jinja templates (macros, dashboard, upload, trunks, jobs with breadcrumb + status partial) + vendored HTMX/CSS/JS. |
| `export.py` | `export_run_log()` — writes `assignments.csv` + `deck_responses.csv` into `data/exports/`, prefixing any formula-like cell with `'`. Read-only on the data dir. |
| `prompting.py` | `make_ask()`, `ask_required()`, `ask_confirm()`, `ask_choice()`, and `ask_prefilled()`. The selector is a boxed panel (notes right-aligned to the border, selected row filled edge-to-edge) with a footer advertising only bindings that work: arrows/j/k, Home/End, 1-9, Enter, `Q` (the Quit row when the menu has one, else abort), `H`/`?` for a help overlay, Ctrl-C. There is also a pre-filled line editor, a `_select_many`/`ask_many` picker for the inbox, and non-tty/EOF → `MissingInput`. ESC/Q raise `domain.Cancelled` (deliberately not a `ValueError`, so it is never confused with `MissingInput`). All prompts lead with `▸` (`console.lead`); none use `?`. |
| `inputs.py` | `resolve_inputs(files)` — the named paths, or every deck in `inbox/` — and `scan_folder()`. |
| `trunks.py` | `choose_trunk(portal, wanted, ask)` → `(trunk, carrier_name)`: exact name match, else a numbered menu. Ambiguous names always reach the menu. |
| `report.py` | `print_report()` - the run log printed before anything is created. It prints the first five converted rows (`_print_preview`) so the human reviews real prefixes and rates, not a row count. `print_diff()` renders the rate diff against the live deck. Plus `print_first_error()`. |
| `panel.py` | The control-panel views: status box, deck history, trunk status, assignment rows and the right-hand menu notes. No writes; the CLI passes its `Portal` factory in so tests can still substitute one. Keeping these out of `dumm_e.py` lets `--version`/`--status` stay lightweight. |
| `publish.py` | `publish()` — reuse-or-create the deck (never a duplicate), upload each CSV, append the raw response to `deck_responses.jsonl`, and delete a deck created in this run if the upload failed. **Verifies the import**: it counts the *records* in the file it just wrote (via `csv.reader`, so a quoted newline is one record, not two) and compares that to the switch's `imported`. `errors == 0` is not proof of a full import, so a shortfall sets `PublishResult.partial`, fails the run, and deliberately keeps the deck (deleting a partially-filled deck would destroy the evidence) so the caller does not archive the sources. **Verifies the reload**: an explicit `reload_pushed: false` warns and sets `PublishResult.reload_pending` without failing — the change is stored but not live. Returns a `PublishResult` carrying the deck id so assignment can follow. A `pending` create intent (`operations.py`) is written before the create call; a crash is resumed by reusing the deck of that name instead of creating a second one. |
| `assignments.py` | SQLite queue (`data/dumm_e.db`, schema v3 with nullable `job_id`): `schedule` (re-schedules failed/cancelled), `schedule_job` + `pending_for_trunk` (atomic cancel+create replacement for dashboard jobs), `due`, atomic `claim`, `finish`, `reclaim_stale`, `list_all`, `cancel`, `get`, `set_previous_deck`, `mark_rolled_back`. `previous_captured` separates "the trunk had no deck" from "we never looked", which is what makes rollback safe. WAL + short transactions so the CLI and the worker can share it. **`_migrate` returns immediately when `PRAGMA user_version` is already current** — writing it is a transaction with an fsync, and `connect()` runs on every queue read, so an unconditional write cost ~75 ms per call against a 0.15 ms SELECT. |
| `setup_check.py` | The cold-start gate: are portal credentials present, and is the inbox usable? `blocking()` is true only for a real blocker. Run at launch so a fresh clone is told what is missing before it picks files and a trunk, instead of failing later. |
| `scheduling.py` | `schedule_after_upload()` — the separate prompt: **date and time**, both pre-filled (the effective date, and the current clock time), both validated so a typo re-prompts. The picker speaks local time and converts once into the queue's UTC instant via `dates.to_local_instant`; the confirmation shows both zones. `--assign-date` alone still means 00:00 UTC, so existing automation keeps its meaning. Past instants assign immediately. |
| `worker.py` | `run_due()` / `run_job()` — verify the deck, PATCH `rate_deck_id`, **read the trunk back and require it to point at the deck** (invariant I6; a silent no-op fails the job), exponential retry (up to 3×), reclaim stale jobs, audit to `data/assignments.jsonl`, and report each job. For assignments linked to a dashboard job it records `previous_deck_id` and moves the job `scheduled → active` after a verified activation. `rollback_job()` reverses a completed assignment: restores the recorded `previous_deck_id` (or clears the field), reads the trunk back to confirm, stamps `rolled_back_at`, then deletes the rolled-back deck only when Dumm-E created it and no trunk (outbound/inbound) still references it (recording `deck_deleted` / `deck_delete_skipped` / `deck_delete_error`; rollback still succeeds if kept), and audits it. It refuses when the job never completed, when no prior deck was captured, when the trunk has been re-pointed since, or when the read-back does not match — overwriting newer state with history is worse than doing nothing. |
| `scheduler.py` | One interface, two supervisors. `backend()` is the only place that branches: `schtasks` on Windows, a continuous systemd user service on Linux, `unsupported` otherwise. `task_status()` / `installed()` / `worker_health()` / `install(interval_minutes)` / `remove()` behave identically either way, so the control panel never checks the OS. The run interval (5/10/15/20/30/60/120 min) applies to the Windows Task Scheduler path and is saved in `state.json`; Linux runs a ~15 s tick service and reports health via the DB heartbeat. Reads back enabled state, last run and last exit code so the UI reports real worker health rather than mere registration. A non-US Windows date format is reported as a locale problem rather than “never ran”. Also usable as `python scheduler.py status` / `install --interval 15`, and `python dumm_e.py --status` prints the same health for scripts/SSH. |
| `worker_schedule.py` | Pure translation between a chosen interval and each scheduler's language: `schtasks_args()` (`/SC MINUTE /MO 15`, `/SC HOURLY /MO 1`) and `on_calendar()` (`*-*-* *:00/15:00`, `hourly`). `normalise()` snaps any stray value to an allowed slot, so a hand-edited state file can never produce a schedule the backends cannot express. No I/O. |
| `worker_check.py` | The read-only self-check (`--test-worker`, or Worker Settings → Test Worker). Returns `Check(name, level, detail)` rows for: scheduler present, installed, enabled, survives logout, next run/interval (Windows) or the DB heartbeat (Linux continuous service), active TUI/tray session (Windows), queue readable, a real portal login, and the persisted Portal API canary state (`ok`/`warn`/`fail`). Nothing is created, claimed or assigned. Exit code is non-zero when any check fails, so it doubles as a health probe. |
| `portal_contract.py` | Read-only portal API contract probe for `--check-portal` and the worker canary: validates carriers/rate-decks/trunks list shapes, the selected trunk, trunk detail, active deck detail (`id/name/rate_count/enabled`), row count, a one-row `rates_sample` when available, and optionally active-deck rows via export. Each check records a structured failure `kind`, HTTP status, method and endpoint. Never writes to the switch. |
| `portal_health.py` | Portal API contract health: persists per-check state in `portal_health` (`ok` / `degraded` / `broken`, failure kind, consecutive failures, first failure, last success), computes overall state, sends transition-only alerts (`portal_api_broken` / `portal_api_urgent` / `portal_api_recovered`) with at-risk work details and hourly reminders, tracks 30/10-minute pre-activation probe markers, records classified live-operation failures, and exposes `summary()` plus the fail-safe `blocks_mutations()` gate. Web/CLI only read it. |
| `session_lock.py` | The cross-process “is a TUI or tray alive?” lock. The panel and tray hold it; on Windows `required()` is true so `--run-scheduled` skips when nobody holds it, stopping the worker when the app is shut down. On a headless Linux host `required()` is false — the continuous systemd service runs unattended. |
| `worker_lock.py` | The single-instance advisory lock (`data/worker.lock`) held by `daemon.run_forever` (`--worker`). A second worker refuses to start (exit 2) instead of claiming the same commands and due assignments; the OS releases the lock automatically if the process dies. |
| `tray.py` | Windows system-tray daemon: holds the session lock, offers Open Control Panel / Run Due Assignments / Quit, and disappears when Quit is chosen. |
| `systemd_timer.py` | The Linux half: generates the continuous `dumm-e-worker.service` (`Type=simple`, `ExecStart=... dumm_e.py --worker`, `Restart=on-failure`, logs to `logs/worker.log`), retires the legacy hourly timer/oneshot, enables it with `systemctl --user`, reads back `ActiveState`/`SubState`/`ExecMainStartTimestamp`/`ExecMainStatus` + lingering; active=ok, failed=fail. An unreachable user D-Bus is an actionable error. |
| `pipeline.py` | `convert_files()` — six named steps: read, billing cycle, convert, merge, validate, date, stamp, write. Returns a `Conversion`. No network. The billing cycle is **remembered per trunk** in `state.json` (`billing_cycle:<trunk>`, global as fallback; `_ask_billing_cycle` puts the last answer first and pre-selects it, so a repeat run is one Enter); `--billing-cycle` overrides without teaching. |
| `portal.py` | The only module with portal URLs. Login, list carriers/trunks/decks, find a deck by name, get a deck/trunk, `get_trunk_active_deck_id`, `get_deck_rows` (the active deck's rates, for the diff — paginated past the 50k list guard), `probe_rates` (one-row read-only sample for the canary), `assign_rate_deck` (PATCH `rate_deck_id`), create a deck (`lrn_billing=true`), upload a CSV via the async import job and poll it, delete a deck (orphan cleanup). Every response is schema-validated and failures raise `PortalContractError` classified as endpoint moved, auth, schema, HTML login page, rate limited, server error/unreachable or HTTP error. |
| `dumm_e.py` | The Dumm-E CLI: argument parsing (`--version` prints one plain line and `--status` prints worker health, both without a banner or setup prompt; `--dry-run` converts and validates without touching the portal, `--no-diff` skips the active-deck comparison, `--status --json` emits a machine-readable probe, `--worker` runs the continuous dashboard worker, and `--hash-password` prints a `WEB_PASSWORD_HASH`), the control panel (Convert & Upload Ratedeck / What's Live / Scheduled Assignments / Run Due / Worker Settings / Open Folders / Quit) with submenus, wiring, and the exit code. There is **no in-app login**: credentials are edited in `.env` by hand, and `_needs_setup` only explains the file. `menu_items()` drops Open Folders where no file manager exists. "Choose files from another folder" uses a native `tkinter` dialog when a display is available and falls back to a typed path otherwise. `_run_action` catches `Cancelled`, so backing out of any submenu or prompt repaints the panel instead of ending the program. `_gather_state()` is cached for `STATE_TTL_SECONDS` and invalidated after every action, so a burst of repaints costs one read. `--run-scheduled` takes a separate presentation path (`_run_scheduled_logged`) that writes one timestamped line per run instead of a banner, because a headless worker's output is read hours later. Panel views live in `panel.py`; `convert_files()` is a lazy wrapper so `--version`/`--status` do not import pandas or the pipeline. The panel releases its session lock on exit and, on Windows, starts the `--tray` daemon. |
| `state.py` | The last-used choices (`last_trunk`, `billing_cycle`, `worker_interval`) in `data/state.json`. A corrupt or unreadable file is ignored rather than fatal - a preference is never worth failing a run over. |

### Data flow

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
11. **Worker** — on the Linux VPS the continuous `python dumm_e.py --worker` systemd service ticks every
    ~15 s and assigns every due job; on Windows, `python dumm_e.py --run-scheduled` runs from Task
    Scheduler at the chosen interval (plain cron can run the same one-shot on servers without a
    service). Either path verifies the deck is enabled with rates, PATCHes `rate_deck_id` onto the
    trunk, retries 3×, and appends the result to `data/assignments.jsonl`. Jobs already pointing at
    the deck are a no-op.

### Worker path

The convert path above is one half. The other half runs headless, and has its own modules (the Linux VPS uses the continuous `--worker` service; Windows/cron use the one-shot `--run-scheduled` path):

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

## 9. Portal API and switch learnings

### Portal API (all under `{PORTAL_BASE_URL}/api/admin/v1/`)

| Method | Path | Used for |
|---|---|---|
| POST | `session/login` | cookie session |
| GET | `carriers?limit&offset` | carrier names |
| GET | `carrier-trunks?limit&offset` | trunk menu |
| GET | `carrier-trunks/{id}` | read a trunk (current `rate_deck_id`) |
| PATCH | `carrier-trunks/{id}` | assign a deck via `rate_deck_id` |
| GET | `rate-decks?limit&offset` | duplicate-name check |
| GET | `rate-decks/{id}/rates` | paced 500-row fallback for active-deck diff rows |
| POST | `rate-decks/{id}/rates/export` | async CSV export of active-deck rows (poll `jobs/{id}`, download `jobs/{id}/file`) |
| GET | `rate-decks/{id}` | verify a deck before assigning |
| POST | `rate-decks` | create deck (`lrn_billing: true`) |
| DELETE | `rate-decks/{id}` | remove a deck left empty by a failed upload |
| POST | `rate-decks/{id}/rates/import` | multipart upload (field `file`) → 202 + job id |
| GET | `jobs/{id}` | poll the import job until `done` |

### Portal API contract health and fail-safe gate

The switch provider can change endpoints or response shapes at any time. Dumm-E treats each switch
call as a typed contract and monitors it continuously:

- **Response validation (`portal.py`)**: required fields/types are checked on list wrappers,
  carriers/trunks/decks, deck detail (`id`, `name`, `rate_count`, `enabled`), trunk detail
  (`id`, `name`, `rate_deck_id`), the rates sample, create-deck (`id`, `name`; `reload_pushed`
  stays optional — absent means unknown), upload polling (`state`; a `done` result must contain
  `imported` and `errors`), and deletes. Failures raise `PortalContractError` classified as
  `endpoint_moved` (404/405/410), `auth` (401/403), `schema` (2xx with a missing/renamed field),
  `login_html` (an HTML/login page instead of JSON), `rate_limited` (429),
  `server_error`/`unreachable` (5xx/network/timeout), or `http_error`.
- **Read-only canary (`portal_contract.py`, `portal_health.py`)**: the continuous worker runs it on
  startup and every `PORTAL_HEALTH_INTERVAL_SECONDS` (default 600). It logs in, reads carriers,
  rate-decks, carrier-trunks, one trunk (default `BTCL TNT TRUNK`, `PORTAL_HEALTH_TRUNK_NAME`), the
  active deck detail, and a one-row rates sample (`probe_rates`). It never creates, deletes or
  assigns anything; the export/row check stays manual (`--check-portal-export`) and `--self-test`
  remains an explicit operator action.
- **States and persistence**: per-check rows in `portal_health` (migration
  `009_portal_health.sql`) store state (`ok` / `degraded` / `broken`), failure kind, method,
  endpoint, HTTP status, consecutive failures, first failure, last failure, last success and last
  checked. Definitive failures break immediately; transient failures (timeout/5xx/429) become
  `broken` after `PORTAL_HEALTH_FAILURE_THRESHOLD` (default 2) consecutive probes and stay
  `degraded` until then.
- **Live-operation failures**: classified failures from real worker operations (assign, upload,
  diff, rollback) are stored as `operation:*` rows alongside canary checks. A passing canary never
  deletes them; they clear when the same endpoint operation succeeds, or expire after
  `PORTAL_HEALTH_OPERATION_TTL_SECONDS` (default 3600). Plain transport errors
  (`requests.Timeout`/`ConnectionError`) are classified as `unreachable` and recorded too.
- **Pre-activation checks**: `PORTAL_PRECHECK_MINUTES` (default `30,10`; empty/`0` disables) marks
  each pending activation's approaching windows in `settings`; crossing one triggers a fresh canary
  even between regular intervals so an outage is caught before the deck is due. Markers for
  completed or rescheduled assignments are cleaned up automatically.
- **Alerts (`notify.py`)**: state-transition notifications only — `portal_api_broken` /
  `portal_api_urgent` on entering broken (urgent when a pending activation is due within
  `PORTAL_HEALTH_URGENT_HOURS`, default 4), a fresh alert if the portal degrades and breaks again,
  a reminder every `PORTAL_HEALTH_REMINDER_SECONDS` while still broken, and `portal_api_recovered`
  when healthy again. The message names the endpoint and
  failure kind, first-failure/last-success times, pending assignments/approved jobs and scheduled
  activations at risk, plus a next step. Existing Slack/Discord/webhook/Telegram channels apply; no
  external dead-man's-switch is configured by default.
- **Fail-safe gate**: while `broken`, the worker pauses mutating portal operations (due
  assignments, commands, diffs and approved publishes) and leaves the work in place to resume
  automatically once a probe recovers; a definitive contract failure mid-tick stops further work
  in that tick. Assignment retries are skipped for definitive contract errors and recorded on the
  health page; transient errors keep the existing backoff. Pending activations overdue by more than
  `ASSIGN_MAX_LATENESS_HOURS` keep the existing missed-schedule review path, and converted CSVs
  remain downloadable for manual portal upload.
- **Visibility**: Settings (`/system#portal-health`) shows the per-endpoint table and state; every
  page shows a banner when broken/degraded; `--status --json` includes a `portal_api` block and
  exits non-zero when broken; `--test-worker` adds a `Portal API` check. The web process only reads
  the stored state; it never probes the portal.

Optional env knobs: `PORTAL_HEALTH_ENABLED` (default `1`), `PORTAL_HEALTH_INTERVAL_SECONDS`,
`PORTAL_HEALTH_FAILURE_THRESHOLD`, `PORTAL_HEALTH_REMINDER_SECONDS`,
`PORTAL_HEALTH_URGENT_HOURS`, `PORTAL_HEALTH_TRUNK_NAME`, `PORTAL_HEALTH_PAUSE_ON_BROKEN` (default
`1`), `PORTAL_HEALTH_OPERATION_TTL_SECONDS`, `PORTAL_PRECHECK_MINUTES`.

### SwitchPortal Admin API — learnings

Base URL: `https://switchportal.instacall.digital`
API prefix: `/api/admin/v1`

#### Authentication

The admin API accepts **either** a session cookie **or** a bearer API key. Without one of them every request returns `401`.

##### Session login (username + password)

```http
POST /api/admin/v1/session/login
Content-Type: application/json

{ "username": "<PORTAL_USERNAME>", "password": "<PORTAL_PASSWORD>" }
```

Returns `200` with the user profile (id, name, email, permissions, features) and sets the cookie:

```
__Host-nx_adm=<token>; Path=/; HttpOnly; Secure; SameSite=Strict
```

The account must hold the `api.access` permission (and `api.create` for POST, `api.edit` for PUT/PATCH).

The portal is **not IP-restricted** (owner, 2026-12-09), so a VPS worker is not blocked by an
allowlist.

##### API key (alternative)

Send `Authorization: Bearer nvx_adm_...`. The error hint when no auth is present:

```
"detail": "missing or malformed API key (expect: Authorization: Bearer nvx_adm_...)"
```

#### Error format (RFC 7807)

Every error is `application/problem+json`:

```json
{
  "type": "about:blank",
  "title": "bad request",
  "status": 400,
  "detail": "prefix is required",
  "instance": "/admin/v1/rate-decks/199/rates",
  "request_id": "..."
}
```

#### Rate deck — object shape

`GET /api/admin/v1/rate-decks/{id}` returns:

```json
{
  "id": 199,
  "name": "BTCL TNT RATE 11/14/2026",
  "type": "carrier",
  "currency": "USD",
  "mode": "npanxx",
  "description": "BTCL TNT RATE 11/14/2026",
  "enabled": true,
  "lrn_billing": true,
  "effective_date": "",
  "billing_cycle": "6/6",
  "rate_count": 242846,
  "prefix_count": 242846,
  "assigned_count": 0
}
```

- `type`: `carrier` | `customer`
- `mode`: `npanxx` (NPA-NXX prefix pairs)
- `rate_count` / `prefix_count`: number of rate rows in the deck

##### List decks

`GET /api/admin/v1/rate-decks` → wrapped list:

```json
{ "limit": 50, "offset": 0, "rate-decks": [ ... ] }
```

##### Create deck

`POST /api/admin/v1/rate-decks` with body:

```json
{
  "name": "BTCL TNT 11/14/2026",
  "type": "carrier",
  "currency": "USD",
  "mode": "npanxx",
  "description": "BTCL TNT 11/14/2026",
  "enabled": true,
  "lrn_billing": true
}
```

Returns `201` with a minimal confirmation:

```json
{ "id": 199, "name": "BTCL TNT 11/14/2026", "reload_pushed": true }
```

Naming convention: `[Carrier] [Trunk] [Date MM/DD/YYYY]`, e.g. `BTCL TNT 11/14/2026`.

#### Rate row — object shape

`GET /api/admin/v1/rate-decks/{id}/rates` returns a paginated, wrapped list:

```json
{
  "limit": 100,
  "money": true,
  "offset": 0,
  "rate_deck_id": 199,
  "rates": [
    {
      "id": 34292879,
      "prefix": "1201200",
      "destination": "NANPA",
      "inter_rate": "0.000213",
      "intra_rate": "0.000213",
      "indeterminate_rate": "0.000213",
      "flat_rate": "0.000000",
      "connect_fee": "0.000000",
      "init_duration": 12,
      "increment": 6,
      "enabled": true,
      "grace_time": 0
    }
  ]
}
```

Pagination is `limit` / `offset` query params.

**Important type quirk:** money fields are returned as **strings** on GET (`"money": true` signals decimal-as-string), but must be sent as **numbers** on POST/PUT. Sending a string money value produces `400 "malformed JSON request body"`.

#### Uploading rates — three methods

All under `/api/admin/v1/rate-decks/{id}/rates...`

##### 1. CSV file import (async — best for bulk)

```http
POST /api/admin/v1/rate-decks/{id}/rates/import
Content-Type: multipart/form-data

file = <CSV file, max 100 MB>
```

Returns `202 Accepted` with a job handle:

```json
{
  "id": "081ff6d3c31684f8",
  "kind": "rate_import",
  "title": "Rate upload · BTCL TNT RATE 11/14/2026",
  "state": "queued",
  "phase": "",
  "done": 0,
  "total": 0,
  "percent": null,
  "message": "",
  "started_at": "2026-11-13T22:40:12Z",
  "finished_at": null,
  "result": {},
  "has_errors_file": false,
  "cancelable": true
}
```

Poll until `state == "done"`:

```http
GET /api/admin/v1/jobs/{job_id}
```

Final job object:

```json
{
  "id": "081ff6d3c31684f8",
  "kind": "rate_import",
  "title": "Rate upload · BTCL TNT RATE 11/14/2026",
  "state": "done",
  "phase": "import",
  "done": 1,
  "total": 1,
  "percent": 100,
  "message": "",
  "started_at": "2026-11-13T22:40:12Z",
  "finished_at": "2026-11-13T22:40:13Z",
  "result": {
    "deleted": 0,
    "effective_date": "2026-11-13",
    "errors": 0,
    "imported": 1,
    "mode": "npanxx",
    "replaced": false
  },
  "has_errors_file": false,
  "cancelable": false
}
```

`result.errors` > 0 means some rows failed. `has_errors_file` indicates an errors download is available.

###### CSV format

Dumm-E uploads exactly this header, and the live portal accepted it during imports:

```
prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,increment,grace_time,effective_date
```

Column → field mapping:

| CSV column           | Rate field            |
|----------------------|-----------------------|
| prefix               | prefix (required)     |
| destination          | destination           |
| inter_rate           | inter_rate            |
| intra_rate           | intra_rate            |
| indeterminate_rate   | indeterminate_rate    |
| connect_fee          | connect_fee           |
| init_duration        | init_duration (int)   |
| increment            | increment (int)       |
| grace_time           | grace_time (int)      |
| effective_date       | effective_date        |

The portal's historical/example documentation used a Title Case 9-column header
(`Prefix,Destination,Inter Rate,…`) without `effective_date`. That is not what Dumm-E sends;
the snake_case 10-column form above is the one used in live uploads.

Not present in the CSV but set by the import: `flat_rate` (default `0`), `enabled` (default `true`).

##### 2. Single rate (sync)

```http
POST /api/admin/v1/rate-decks/{id}/rates
Content-Type: application/json

{ "prefix": "1201200", "destination": "NANPA", "inter_rate": 0.000213, ... }
```

- Only `prefix` is strictly required (a bare `{ "prefix": "..." }` succeeds).
- Money fields are **numbers** on POST.
- Returns `201`:

```json
{ "id": 34535729, "rate_deck_id": 199, "reload_pushed": true }
```

- Duplicate prefix → `409` `"prefix already exists in this deck"`.

##### 3. Bulk JSON (sync)

```http
POST /api/admin/v1/rate-decks/{id}/rates/bulk
Content-Type: application/json

{ "rows": [ { "prefix": "...", "inter_rate": 0.001, ... }, ... ] }
```

- Field name is `rows` (an array of rate objects; money numeric).
- Returns `200` with a synchronous import result:

```json
{
  "deleted": 0,
  "effective_date": "2026-11-13",
  "errors": 0,
  "imported": 1,
  "mode": "npanxx",
  "rate_deck_id": 199,
  "reload_pushed": true,
  "replace_scheduled": "",
  "replaced": false
}
```

#### Python example (login → upload CSV → poll)

```python
import os
import time

import requests

BASE = "https://switchportal.instacall.digital"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")

s = requests.Session()
s.headers.update({"accept": "application/json", "user-agent": UA, "origin": BASE})

# 1. login
s.post(BASE + "/api/admin/v1/session/login",
       json={"username": os.environ["PORTAL_USERNAME"],
             "password": os.environ["PORTAL_PASSWORD"]})

# 2. upload CSV (async)
with open("BTCL_TNT_TRUNK_11_06_2026_rates.csv", "rb") as f:
    resp = s.post(
        f"{BASE}/api/admin/v1/rate-decks/199/rates/import",
        files={"file": ("rates.csv", f, "text/csv")},
    )
job = resp.json()          # 202, has "id"
job_id = job["id"]

# 3. poll until done
while True:
    j = s.get(f"{BASE}/api/admin/v1/jobs/{job_id}").json()
    if j["state"] == "done":
        break
    time.sleep(1)

print(j["result"])  # {"imported": N, "errors": N, "replaced": bool, ...}
```

#### Assigning a rate deck to a trunk

A trunk's assigned deck is the `rate_deck_id` field on the trunk object. `GET
/api/admin/v1/carrier-trunks/{id}` wraps it as `{owner, trunk}`:

```json
{
  "owner": {"id": 59, "name": "BTCL Test Carrier"},
  "trunk": {
    "id": 87,
    "name": "BTCL TNT TRUNK",
    "carrier_id": 59,
    "enabled": true,
    "rate_deck_id": 203,
    "inbound_rate_deck_id": null
  }
}
```

Assign with a **partial** PATCH — only the field that changes. Verified live: this returns `200`
with `{"id": 87, "reload_pushed": true, "updated_fields": 1}` and leaves every other trunk field
untouched (a full-body PATCH reports `updated_fields: 92` and risks clobbering concurrent edits):

```http
PATCH /api/admin/v1/carrier-trunks/87
Content-Type: application/json

{ "rate_deck_id": 412 }
```

For inbound trunks use `{"inbound_rate_deck_id": 412}` instead.

There is **no date/time field**, so the portal assigns immediately; Dumm-E schedules the PATCH
itself (SQLite queue + continuous worker, or Windows Task Scheduler / cron) at the chosen instant
(the CLI prompt accepts local date/time and converts once to UTC; the dashboard accepts UTC only).

#### Gotchas

- Money is numeric on write, string on read.
- The CSV import and bulk return `imported`/`errors` counts; single returns `id`.
- The import is **insert** (not upsert) by default — re-uploading the same prefixes duplicates rows (`replaced: false`).
- All requests need the session cookie (`__Host-nx_adm`) or the `Authorization: Bearer nvx_adm_...` header.
- Deck `199` (created during exploration) has the old name `BTCL TNT RATE 11/14/2026`; correct convention is `BTCL TNT 11/14/2026`. A few test prefixes were inserted while verifying: `9999999`, `7777777`, `7777776`, `7777775`.

## 10. Performance profiling

### How to see where time goes

Timing telemetry is enabled by default (`TIMING_ENABLED=1`) and appends one JSON line per
measured operation to `logs/timings.jsonl` (rotated to `.1` at `TIMING_LOG_MAX_BYTES`, 5 MB).
Nothing in the recording path raises into the app; set `TIMING_ENABLED=0` to disable.

- **CLI:** `python dumm_e.py --timing-report` prints `scope`, `operation`, `count`, `avg_ms`,
  `p95_ms`, `max_ms`, `total_ms` sorted by total time.
- **Dashboard:** `/system` shows the top 10 operations from the last 2000 records (timing summary).
- **Raw:** `logs/timings.jsonl` records have `ts`, `scope`, `name`, `ms` plus context fields
  (`job_id`, `file`, `rows`, `status`, `attempt`, `error`).

Instrumented scopes:

| Scope | Operations |
|---|---|
| `portal` | `GET/POST/PATCH ...` normalized endpoint (ids become `{id}`), status/attempt/error |
| `job_runner` | `process_job`, `read_clean`, `map_to_template`, `validate_write` (rows/file), conversion queue |
| `diff` | `converted_read`, `fetch_active_deck`, `compare` (prefix_count), `save_diff_rows` (rows), `save_unavailable`, `run_diff`, `queue_wait` |
| `publish` | `publish_job`, `upload_rate_deck` (file), `verify_deck_rows` |
| `conversion` | `run_job`, `queue_wait` (background conversion thread) |
| `worker` | active `tick` duration |

### Baseline measured on the VPS (2026-12-15/16)

- Dashboard pages render in **9–13 ms**; static assets **19.6 KB gzipped**.
- Large job conversion (234,207 rows across two CSVs): **23–41 s** total; event-log timings
  showed conversion/validation/archive writes dominating, not the web app.
- First rate-diff fetch against active deck #247 (233,990 rows) with paging was **~3.5 min**,
  dominated by the portal's `rates` endpoint cap (500 rows/page, 120 requests/min/key). **3.1.1**
  adds the switch's async CSV export (`POST rate-decks/{id}/rates/export` → poll `GET jobs/{id}`
  → `GET jobs/{id}/file`): one export/download instead of hundreds of page GETs, with automatic
  fallback to paced paging. Rows are cached on disk (`data/diff_cache`); newly uploaded decks are
  pre-warmed from converted CSV rows at publish time. `timing` scope `portal` records
  `export_deck_rows` duration alongside the individual export/poll/file requests.
- Publish/upload of the 234k-row deck took ~20 s (switch import is async and polled).
- DB grew to ~63 MB mainly from 431,531 rows in `job_diff_rows` (full per-prefix diff storage).

### Optimization guidance

1. **Profile before changing** — run `--timing-report` after a representative job; use the
   `total_ms`/`p95_ms` columns to find the real hotspot.
2. **Python backend stays** — Node/JS would not remove the portal rate limit, pandas/OpenPyXL
   parsing, or SQLite write cost; Python 3.11+ with pandas/FastAPI/SQLite is the right fit.
3. **Likely next wins** (after measurement):
   - Diff compare/save for six-figure decks: stream rows / batch commits; consider storing fewer
     columns per diff row; SQLite `synchronous=NORMAL` (WAL already enabled).
   - Conversion: chunked reading for very large CSVs and vectorized validation checks before
     per-row work; avoid keeping both raw and converted frames in memory longer than needed.
   - Spread uploads: pre-warming cache from converted CSV rows already avoids the paced fetch for
     newly created decks; active-deck fetch remains rate-limited for untouched legacy decks.
4. **Frontend** — keep Jinja + HTMX (current pages are tiny and fast). React/SPA adds build
   tooling/bundle weight and duplicated state for a single-operator dashboard; revisit only for a
   multi-user rich client. Preact/Svelte island if a specific widget needs it later.

## 11. Accessibility, mobile and page weight

Run against the live production dashboard at `https://dumm-e.autovoiceintegration.com` using
Headless Chrome 159 (agent-browser, desktop 1280×900 and mobile 360×800 / 390×844), plus the
automated checks in `tests/`.

### Manual checklist

| Check | Result | Evidence |
|---|---|---|
| Keyboard-only walk-through of upload → review → schedule flow | **Pass** | All controls are native `a`/`button`/`input`/`select`; forms work without JS (HTMX enhances preview/polling; plain POST/303 fallback). Login → system completed by keyboard/fill/click; skip link is the first Tab stop. Upload/review/schedule/rollback forms have labels, focus-visible outlines and submit buttons. |
| Skip link & focus visibility | **Pass** | Browser Tab on `/queue`: `document.activeElement` = `"Skip to content"`, computed `position: fixed`. CSS `.skip-link:focus`, `:focus-visible` outlines for inputs/selects/textareas/buttons/links; `<main id="main-content" tabindex="-1">`. |
| 360px viewport | **Pass** | Browser at 360×800 on `/queue`, `/upload`, `/learning`, `/system`: `documentElement.scrollWidth === window.innerWidth === 360` on all four; no elements past the viewport. Mobile screenshots captured at 390px ([`mobile-queue.png`](docs/screenshots/mobile-queue.png), [`mobile-job.png`](docs/screenshots/mobile-job.png)). |
| Dark mode | **Pass** | `prefers-color-scheme: dark` token overrides; browser `set media dark` screenshot [`system-dark.png`](docs/screenshots/system-dark.png). `<meta name="color-scheme" content="light dark">`. |
| Screen-reader labels on forms | **Pass** | Login accessibility snapshot exposes `textbox "Username"`, `textbox "Password"`, `button "Sign in"`. Every form label is associated via `for`/`id` (or wraps the checkbox). Tables use `<caption>` + `<th scope="col">`; navigation has `aria-label`; status/echo regions use `role="status"` / `aria-live="polite"`; errors use `role="alert"` (focused after HTMX swap). |
| Browser back button after POST | **Pass** | Login POST → 303 redirect to `/system`; browser `back` returns to `Sign in — Dumm-E` without a resubmission prompt. All state-changing handlers use POST/303 (or redirect after error) and are covered by route tests. |
| Worker-down banner | **Pass** | Header shows a `Worker down` pill and a danger banner when the heartbeat is stale/missing; tested by `tests/test_web_shell.py` (and visible when heartbeat is simulated stale). |
| Reduced motion | **Pass** | `@media (prefers-reduced-motion: reduce)` disables animation/transition durations and smooth scrolling. |
| No inline scripts/styles / CSP | **Pass** | Automated regex checks over rendered pages (`test_web_d6`, `test_web_d8`, `test_web_security`); all JS/CSS from `/static/`, CSP set by `SecurityHeadersMiddleware`. |

Known limitation: a real human screen-reader session (NVDA/VoiceOver) was not run in this
environment; the accessibility tree and DOM labeling were reviewed via the browser snapshot and
tests. Re-run the manual keyboard/screen-reader pass on the Windows target before handover if
required.

### Page-weight and performance budget

Measured on the live VPS over HTTPS with an authenticated request (best of 3):

| Page | Status | HTML bytes | Best server time |
|---|---|---|---|
| `/queue` | 200 | 9,894 | 11.2 ms |
| `/jobs/13` (ready_for_review + approve panel) | 200 | 13,743 | 13.4 ms |
| `/system` (worker + recent events + commands) | 200 | 7,084 | 9.8 ms |
| `/learning` | 200 | 8,863 | 12.0 ms |
| `/upload` | 200 | 8,293 | 9.0 ms |
| `/audit` | 200 | 3,390 | 8.6 ms |

- HTML budget ≤ 100 KB: **pass** (largest observed 13.7 KB).
- Static assets ≤ 60 KB gzipped: **pass** — `app.css` 2,536 + `app.js` 680 + `htmx.min.js` 16,355
  = **19,571 bytes gzipped**.
- Every authenticated page renders in < 150 ms: **pass** (9–13 ms observed).
- Large tables are paginated/streamed; diff and preview queries use indexes and existing D2/D3
  tests cover pagination/sorting/filtering and 100k-row timing (`tests/test_web_d3.py`,
  `tests/test_web_d2.py`).
- One short SQLite connection per request/worker tick, WAL mode, busy timeout (existing `db.py`).

## 12. Implementation status, planning notes and roadmap

### Where it stands

Dumm-E CLI converts a carrier's rate-deck file into the SBC switch's template and uploads it as a
live rate deck, with a separate scheduled-assignment step. It runs on a Windows terminal and on a
headless Linux server, with the same code and the same commands.

| | |
|---|---|
| Application | 16,679 lines across 72 Python files (+ webapp/ templates & static) |
| Tests | 1493 tests, ~115 s |
| Dependencies | pandas, numpy, openpyxl, requests, python-dotenv (offline except `portal.py`); dashboard: fastapi, uvicorn, jinja2, itsdangerous, python-multipart, vendored HTMX |
| Storage | SQLite store (`data/dumm_e.db`: assignments + jobs/commands), JSONL audit logs, `state.json` for last choices |
| Platforms | Linux VPS production target (continuous systemd user service, nginx/TLS, nightly backup timer); Windows Task Scheduler/tray scripts remain for optional local desktop use |

Nothing in the test suite touches the live portal — `tests/conftest.py` redirects every persistent
path to a temp directory, so tests cannot pollute real data.


### Implemented by area (CLI core)

#### Reading carrier files (`cleaner.py`, `inputs.py`)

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

#### Conversion (`mapper.py`, `validator.py`, `dates.py`, `domain.py`)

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

#### Publishing to the switch (`publish.py`, `portal.py`)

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

#### Scheduled assignment (`scheduling.py`, `assignments.py`, `worker.py`)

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

#### Worker supervision (`scheduler.py`, `systemd_timer.py`, `worker_schedule.py`)

- One interface, two backends, chosen by `backend()`: `schtasks` on Windows, a **continuous systemd
  user service** on Linux. Nothing else in the codebase branches on OS.
- **Configurable interval (Windows):** `(5, 10, 15, 20, 30, 60, 120)` minutes, translated to
  `/SC MINUTE /MO 15` or `/SC HOURLY /MO 1` by pure functions. `normalise()` snaps any stray value
  to an allowed slot, so a hand-edited state file cannot produce a schedule the backends cannot
  express. Persisted in `state.json`; changing it reinstalls so the change actually takes effect.
  On Linux the continuous `--worker` service ticks about every 15 s instead of polling on an interval.
- Reads back **real** health: registered, enabled, last run, last exit code, next run, and the
  interval actually in force (read from the unit file, not from saved state). On Linux: service
  `ActiveState`/`SubState`, start timestamp/status, heartbeat freshness and lingering.
- Surfaces the logout trap on both platforms: Windows `interactive only`, Linux missing
  `loginctl enable-linger` — a worker that dies at logout must never look healthy.
- The systemd unit prefers the project `.venv`, quotes paths with spaces, logs to `logs/worker.log`,
  and reports an unreachable user D-Bus as an actionable error.
- A non-US Windows regional date format is reported as a locale problem, not “never ran”. Windows
  remains the local desktop/development target; the Linux VPS is the unattended production worker.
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
  it, so `session_lock.required()` is false there and the continuous service runs unattended. Tray → Quit
  stops the background worker; Tray → Open Control Panel hands the lock back to the panel.

#### The interface (`ui.py`, `prompting.py`, `dumm_e.py`, `report.py`)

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
  and names the exact `.env` line to edit. Portal credentials are edited by hand so a typo cannot
  overwrite a working password; the dashboard password itself can be changed in Settings after
  verifying the current one (written to SQLite, never to `.env`). Scoped to interactive conversion
  runs only; `--run-scheduled`, `--test-worker`, `--status`, `--list-assignments` and friends are
  never blocked behind a prompt.
- **Failures are visible.** Failed assignments appear in the Status panel with a `[FAIL]` badge, and
  the menu note leads with them. Previously a job that failed three times showed "Pending none".
- **Terminology is capitalised** in titles, labels and status values; `▸` prompt questions stay
  lowercase.
- **Billing cycle is remembered per trunk** — each trunk's last answer is listed first and
  pre-selected, so a repeat run is one Enter; an unseen trunk falls back to the global value.
  `--billing-cycle` overrides without teaching.
- `--version` prints one plain line.

#### Performance and correctness fixes made along the way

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

### Planning invariants and original-plan adaptations

The original project and dashboard plans were lean-build plans. Their still-relevant
rules are retained here; where the original plan conflicted with the product owner's later
decisions, the owner decisions in §1 and the current implementation win.

**Project invariants** (status in the current build):

| # | Invariant | Current implementation |
|---|---|---|
| I1 | AI output is a suggestion only; Python validates and executes every operation. | No LLM/email path exists (deferred/out of scope); ambiguous layouts stop and ask a human. |
| I2 | All rate math uses `decimal.Decimal`; floats never touch rates. | Rates stay exact text end to end; `Decimal` is used for comparisons/diffs. |
| I3 | Uploaded rows == rows stored on the switch, otherwise the job is blocked. | CLI publish verifies record count vs `imported`; dashboard `job_publisher` verifies imported + deck `rate_count`. |
| I4 | Rate diff compares against the deck currently assigned to the trunk on the switch. | CLI diff and dashboard `diff_runner` fetch the live active deck (`get_deck_rows`). |
| I5 | An intent record is saved before every mutating portal call; retries never create duplicates. | `operations.py` pending create intent + deck-name lookup/reuse; `owned_decks` records Dumm-E-created decks. |
| I6 | After activation, read the trunk back and verify it equals the intended deck. | `worker._verify_assigned` requires read-back after PATCH and rollback; silent no-op fails. |
| I7 | Store the previous active deck before activation so rollback is possible. | `previous_deck_id` + `previous_captured` are stored on the assignment/job; rollback restores and verifies. |
| I8 | Every deck requires human approval. | CLI conversion validates; dashboard Review approval is mandatory and server-checked. |
| I9 | Scheduled times are UTC only and shown as UTC before confirmation. | Dashboard scheduling is UTC only; CLI assignment prompt takes local date/time, shows both zones, stores UTC once. |
| I10 | Learned mappings are scoped, attributable and reversible; never learn globally. | **Superseded for column names by owner decision 5:** global column aliases are shared; transforms/profiles stay carrier-scoped, aliases remain scoped and reversible. |
| I11 | Create a deck only after conversion, validation and human approval. | CLI validates before create; dashboard approval rules block until conversion/validation/diff/confirmations pass. |
| I12 | Only one pending/running activation per trunk. | Atomic queue transaction + replacement confirmation; dashboard blocks pending/running conflicts. |
| I13 | Every state transition is written to the audit log. | `job_events`, JSONL assignment/worker/web/admin audit logs, `owned_decks`. |
| I14 | "LRN billing" is always ticked on deck creation. | `lrn_billing=True` on every CLI and dashboard create call. |

**Dashboard plan rules retained:**

- Server-rendered Jinja2 + HTMX, no SPA/node/npm build step; all assets vendored, no CDN.
- Thin routes; the web process never makes mutating portal calls — it writes DB state and a
  `commands` row, and the worker executes. Web and worker communicate only through SQLite (plus
  JSONL audit files).
- Single-operator auth (scrypt hash, signed 12 h cookie, per-session CSRF, login throttle, CSP and
  security headers); every POST is CSRF-protected and every route except `/login`, `/healthz` and
  static assets requires auth.
- No inline scripts/styles; Jinja autoescape; CSV downloads and exports pass the formula-injection
  guard; uploads are extension/size checked and archived with SHA-256 names.
- Semantic HTML, keyboard reachable, 360px responsive, light/dark via `prefers-color-scheme`,
  reduced-motion support; large tables paginated/streamed server-side with a 100k-row performance
  budget.
- Dashboard implementation choices: preview CSV rows stream by byte offset (no preview table);
  queue rows poll at 10 s (activity pill 3 s; polling pauses while editing/hidden); typed
  confirmations are `ROLLBACK` and `REPLACE`; dashboard times are UTC only; audit "operator" is the
  single configured `WEB_USERNAME`.
- The flat-module repo layout was kept instead of a `dummy/` package rename; the dashboard shares
  `data/dumm_e.db` with the assignments queue via `schema_migrations`, and Linux supervision moved
  from the original hourly timer to the continuous `dumm-e-worker.service`.

### Live verification and production evidence

- **2026-12-10 — Windows desktop acceptance:** dry-run on the BLC fixture; live upload/assignment/
  rollback/delete on **BTCL TNT TRUNK only** (deck #248, previous #246 restored); tray/session-lock
  behavior checked.
- **2026-12-14 — live read-only diff:** against **BTCL TNT TRUNK** with active deck #250
  (29,479 rates); `get_deck_rows` returned every row with money as strings and the BLC diff +
  `delta_as_full` warning rendered correctly. Nothing on the switch changed.
- **2026-12-15 — live CLI end-to-end:** ANI fixture → deck #252 → 13/13 rates verified → diff
  against #250 → scheduled → worker activated/read-back #252 → rolled back to #250 → deck deleted.
- **2026-12-15 — dashboard D0–D8 live checks:** queue/upload/processing/preview/diff/approval/
  publish/schedule/activation/rollback/learning/audit/backup flows were exercised on the VPS over
  HTTPS, using **BTCL TNT TRUNK only**; created decks (#253, #255, etc.) and test rows were cleaned
  up, with #250 restored. Backup → verify → restore round-trip succeeded with services stopped; the
  backup timer was enabled and run.
- **2026-12-18 — current VPS verification:** `/dashboard`, `/audit?view=admin`, and
  `/audit?view=security` returned 200; HSTS present; backup audit archive created and verified;
  `--self-test` passed on **BTCL TNT TRUNK only** (scratch deck #273 created, previous deck #263
  restored, deck #273 deleted).
- **Current local state:** version `3.14.1`, branch `main`, **1493 tests passing**, `ruff check .`
  clean. Nothing in the test suite touches the live portal.

### Known limits and deferred scope

- **D7/M7/M9 email ingestion and AI mapping fallback** are deliberately not built; the product is
  CLI-first with no email reader and no LLM.
- **Trunk aliases** are stored/toggled with carrier/sender-domain scope checks but are currently
  informational: uploads always choose a trunk explicitly and there is no email/domain ingestion path.
- **Notifications** use one configured channel (`NOTIFY_CHANNEL`: Slack, Discord, webhook,
  Telegram, or SMTP email) and are best-effort (no retry queue).
- **Backups:** nightly backup uses a Linux systemd user timer (03:00 UTC, `Persistent`); Windows can
  run `dumm_e.py --backup-db` from Task Scheduler. `pre-restore-*.db` safety copies rotate to
  `PRE_RESTORE_KEEP` (5). Backup/verify failures notify `backup_failed`.
- **Accessibility:** DOM labels and the accessibility tree were reviewed with browser snapshots and
  automated tests; a real human screen-reader walkthrough (NVDA/VoiceOver) has not been run.
- **Missed schedules:** a pending assignment missed by more than `ASSIGN_MAX_LATENESS_HOURS`
  (default 24 h) is marked failed for review without touching the switch; a linked dashboard job
  returns to `uploaded` with a `missed_schedule` event, ready to reschedule.
- **Production target:** Linux VPS behind nginx/TLS; Windows Task Scheduler/tray scripts remain
  optional local-desktop helpers and Windows handover/verification is skipped for `main`.

### What is left / known gaps

No implementation gaps remain open. All six items previously tracked in the status table are done:
systemd path verified on the production VPS (session-lock gate fixed to be Windows-only);
`_deck_records()` no longer re-reads the JSONL per repaint; `UnknownLayout` messages name the
expected columns; the alternate-folder picker opens a native `tkinter` dialog where available;
Deck History lists every saved deck; and the live rate diff was verified read-only on #250.

Historical findings from the 2026-12-09 live logs, kept for operational context:

1. **The Windows worker silently stopped for six hours** — Task Scheduler `Last Result:
   -2147020576` (`0x800710E0`, "refused"): an **interactive-only** task cannot start when nobody is
   logged in. `--test-worker` now warns about this explicitly and translates the result code.
2. **Deck 243 was queued twice**, 30 minutes apart; the second run was an "already assigned" no-op,
   harmless, but duplicate scheduling remains worth watching.
3. **Old application data was deleted** — `dummy.log`/`dummy.db`/`jobs.jsonl`/`audit.jsonl`/
   `trunks.csv`/`.portal-write.lock`/`snapshots/` from the prior email/LLM design were unreferenced.
4. **`data/archive/` holds ~430 MB of historical carrier decks** (kept deliberately; historical
   carrier data, not application state; `data/` is git-ignored).

### Deliberately not done / spec questions answered

- **`.xls` support** — dropped rather than adding `xlrd`; every carrier sample is CSV/XLSX/ZIP.
- **LLM fallback** for ambiguous layouts — stop and ask a human; a wrong guess creates a live billing
  deck (D7/M9 email/AI remains deferred).
- **Windows handover verification** — skipped for `main`; Linux VPS is the production target.
- **Portal IP restriction:** **No** (owner, 2026-12-09); the VPS worker is not blocked by an
  allowlist.
- **Date conflict:** `--effective-date` wins only after explicit confirmation; rejecting it or a
  headless run cannot confirm stops with a clear error. Mixed dates in one file/merge stop and ask
  or require `--effective-date`.

### What we could do next

Most earlier ideas are now done: per-trunk billing cycle, `--dry-run`, rate diff against the live
deck, past-date warning, run-log CSV export, notifications, `--status --json`, archive/deck
retention commands, export-first active-deck fetch, `--self-test`, and the dashboard security,
partial-resume, worker-lock, dependency-pinning and lint hardening. Remaining ideas:

- **A concurrency guard between interactive CLI runs for the same trunk** (worker commands and the
  queue are safe; two humans converting for one trunk at the same time are not).
- **Coverage reporting in CI** (`pytest-cov`, soft threshold) and optionally widening lint beyond
  Pyflakes `F` (e.g. a small bugbear/`B` subset).
- **Split `dumm_e.py`'s subcommand handlers** (backup/retention/status/portal-check) into a small
  `cli_commands.py`, leaving the entry point argument parsing + wiring.
- **Colour-blind check**: status already pairs a glyph and a word with colour, so this is a review,
  not a change.
- **A `--no-color` documented example** for piping into a file.

Explicitly not recommended: auto-assigning on upload; guessing an unknown layout; adding a
dependency for the UI.

### How to verify the current state

```powershell
python -m pytest -q                  # 1493 passed
python dumm_e.py --version           # Dumm-E CLI 3.14.1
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


## 13. Tests

Run the offline suite and linter:

```powershell
python -m pytest -q
ruff check .
```

The suite currently has **1493 tests** and is fully offline: the portal is mocked in CLI tests,
`tests/conftest.py` redirects every persistent path to `tmp_path`, and conversion runs on the
fixtures in `tests/fixtures/`.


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
| `test_db.py` | dashboard migrations (atomic, serialized, partial-install recovery), pragmas, once-per-path schema init, coexistence with the assignments queue |
| `test_jobs.py` | state machine: every allowed edge, disallowed raises, audit rows, files |
| `test_commands.py` | command queue enqueue/claim/finish/stale reclaim |
| `test_health.py` | heartbeat thresholds, system facts, and host System Health metrics (CPU load, RAM/swap, disk, uptime) |
| `test_daemon.py` | tick heartbeat/idle/due assignments/commands, loop survives a raising tick |
| `test_web_security.py` | scrypt hashes, credential check, throttle window, CSRF helpers, CLI hash |
| `test_web_password.py` | Settings password change: current-password verification, validation rules, CSRF/auth, throttling, persistence across restart, `.env` untouched, secret-free logs, fail-closed DB errors, other-session invalidation |
| `test_web_shell.py` | auth coverage of every route, CSRF, login throttle, headers, /system (worker + System Health card), errors |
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
| `test_workflow_revision.py` | auto-start upload once, duplicate-confirm staging token, approval-time schedule choice, publisher auto-schedule/late-time guard, publish retry and activation reschedule, current-step routing, four-step breadcrumb, schedule tabs/prefill, activation notification |
| `test_email_settings.py` | `.env` recipient fallback/import, add/edit/toggle/delete recipients, validation/duplicates/auth/CSRF/audit, delivery-time active-only resolution, sender/subject overrides, test email + cooldown, portal API failure and degraded-threshold emails to active recipients |
| `test_learning_store.py` | fingerprints, carrier-scoped profiles, alias CHECK/scoping/toggles, review-needed flags |
| `test_mapping_runner.py` | mapper column_map/transforms, job mapping vs learned profile, disabling restores needs_input |
| `test_web_d6.py` | mapping tab/preview/validation/remember flow, Learning page/aliases/review flag, Audit filters/pagination |
| `test_backup.py` | online backup/validation/rotation, restore safety copy, CLI backup/verify/restore flags |
| `test_retention.py` | archive cleanup plan/dry-run/apply + CLI |
| `test_deck_retention.py` | Dumm-E switch deck plan/apply/protection/refusal + local per-trunk archive pruning |
| `test_timing.py` | timing record/summarize/disable/rotate/portal endpoint normalization/CLI report |
| `test_activity.py` | background activity labels (conversion/diff/command/idle/down), `/partial/activity` auth+fragment, loading/progress markup |
| `test_portal_contract.py` | read-only portal contract probe success/failure/structured kinds/rates sample/deck-shape/row-shape/missing trunk/no active deck and CLI flags/output |
| `test_portal_health.py` | portal canary persistence, degraded→broken threshold, transition/reminder/recovery alerts, urgent activation alert, 30/10-minute pre-activation probes, fail-safe pause/resume, definitive failures not retried, `--status`/`--test-worker`/Settings/banner integration |
| `test_notify.py` | Slack/Discord/webhook/Telegram/SMTP email payloads, STARTTLS/SSL/plain, recipients/validation, secret redaction, outbox retry/backoff/max-attempts, config-error no-retry, dedupe cooldown, stale-send reclaim, retention pruning, dispatcher, rollback/publish hooks |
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
| `test_portal.py` | HTTP session mock: pagination, retry, trunk read + `rate_deck_id` PATCH, response-schema validation and failure-kind classification |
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
| `test_input_gate.py` | draft input gate, processed-input hashes, stale reprocessing, dedicated task pages |
| `test_deck_ownership.py` | `owned_decks` ledger, operations-log fallback/backfill, forget-on-delete |
| `test_self_test.py` | self-test happy path, trunk refusal, failure cleanup and CLI behavior |
| `test_deploy_assets.py` | deploy script and service/nginx/backup template paths, UMask and HSTS |
| `test_session_lock.py` | TUI/tray session lock and Windows-only scheduled-run gate |
| `test_tray.py` | Windows tray menu actions, lifecycle and session-lock handoff |

`conftest.py` redirects `DECK_RESPONSES`, `INBOX_DIR`, `CONVERTED_DIR`, `ASSIGNMENTS_DB`,
`ASSIGNMENTS_AUDIT` and `STATE_FILE` into `tmp_path`, so no test touches real data or the network.


## 14. Repository layout

Modules and responsibilities are listed in [§8, Architecture](#8-architecture). Top-level files and
data folders:

```
dumm_e.py          terminal CLI entry point (argument parsing, wiring, exit code)
webapp/            FastAPI dashboard app (auth, CSRF, headers, routes, Jinja templates, static assets)
migrations/        numbered dashboard SQL migrations 001_init … 010_notifications
deploy/            service/nginx templates, deploy script support, nightly backup service/timer, logrotate
docs/screenshots/  operator-guide captures (queue/dashboard, job task, schedule, upload, learning,
                   system, mobile and dark mode)
tests/             offline pytest suite + fixtures/golden files
run.bat            launcher: double-click interactive panel or --run-scheduled (Windows)
install.bat        install/remove the Task Scheduler worker (Windows)
run.sh             launcher for Linux/macOS (same arguments as run.bat)
install.sh         install/remove the continuous systemd user service (Linux)
deploy.sh          restart dumm-e-web + dumm-e-worker, wait for /healthz, run --status
requirements.txt   minimal pinned Python dependencies
.env / .env.example  credentials and configuration (`.env` is git-ignored)
inbox/             drop folder for carrier files (git-ignored)
inbox/converted/   converted / merged decks ready to upload (git-ignored)
inbox/processed/   successfully uploaded originals (git-ignored)
data/              SQLite DB, deck responses, assignment/operations/admin audit JSONL, archive,
                   backups, diff cache, state (git-ignored)
logs/              worker/web/security/timing JSONL and plain worker logs (git-ignored)
```


## 15. Release history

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
