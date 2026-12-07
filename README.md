# Dumm-E CLI — carrier rate-deck converter & uploader

Dumm-E CLI takes a carrier's rate-deck file (CSV / XLSX / ZIP), converts it into the SBC switch
template, and uploads it as a new rate deck on the switch portal.

**Flow:** choose file(s) → choose trunk → convert to the SBC template → validate →
create a rate deck → upload the CSV(s).

The portal is live billing infrastructure, so a run goes straight through to create the deck and
upload it — but it stops before writing anything if the converted deck fails validation, and never
creates a second deck with an existing name.

## Converted template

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

## Quick start (Windows)

Requires **Python 3.11 or newer**.

```powershell
cd G:\Workspace\Learn_Dev\Dumm-E
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env        # then fill in PORTAL_USERNAME / PORTAL_PASSWORD
```

## Usage

**Double-click `run.bat`.** It opens a control panel:

```
  ▍ Status
  Inbox        empty
  Pending      1 assignment(s)
  Worker       ✓ ran 45m ago
  Next run     12/08/2026 01:00
  Last trunk   BTCL TNT TRUNK
  worker only runs while you are logged in

  ▍ Options                                   ↑/↓ · Enter
  ❯ Convert & Upload Ratedeck                 inbox: empty
    Scheduled Assignments                     1 pending
    Run Due Assignments
    Deck History                              14 created
    Portal Login
    Hourly Worker                             ✓ ran 45m ago
    Open Folders
    Quit
```

The panel is grouped, and each group is its own small menu that drops back to the panel when you
pick something or hit **Back**:

```
  ▍ Convert & Upload Ratedeck                 ↑/↓ · Enter
  ❯ Convert inbox files                       inbox: 1 file(s)
    Choose files to process...
    Back
```

**Convert inbox files** (the default) scans `inbox\`, lists what it found, prompts for the trunk,
billing cycle, effective date and merge, then converts, creates the rate deck and uploads it.
**Choose files to process...** does the same for any path you name. Converted files are written to
`inbox\converted\`. Other groups: **Scheduled Assignments** (view / cancel pending),
**Hourly Worker** (install / remove), **Open Folders** (inbox, converted, processed, logs).
**Deck History** lists the decks the switch created, read back from `data\deck_responses.jsonl`.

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

### Options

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
| `--run-scheduled` | worker mode: assign every due deck and exit (for Task Scheduler / cron) |
| `--list-assignments` | show scheduled assignments and exit |
| `--cancel-assignment ID` | cancel a pending assignment by id and exit |
| `--menu` | show the interactive control panel |
| `--install-scheduler` / `--remove-scheduler` | install/remove the hourly worker |

The deck is named `[Carrier Trunk] MM/DD/YYYY` — e.g. `BTCL TNT 11/14/2026` (a trailing
`TRUNK` in the trunk name is dropped). The switch's deck-creation response
(`{"id":…, "name":…, "reload_pushed":…}`) is appended to `data/deck_responses.jsonl`, and
"Use LRN for billing" is always ticked. If a deck with that name already exists, Dumm-E CLI asks
whether to reuse it — it never creates a duplicate.

## Scheduled assignment

After a successful upload, Dumm-E CLI offers a **separate** step: *"assign this deck to the trunk on a
date?"*. A yes opens a date pre-filled with the deck's effective date (00:00 UTC; `--assign-date`
skips the prompt, `--assign-now` assigns immediately, `--no-assign` skips the step entirely).

The job is stored in `data\dumm_e.db` and an hourly worker assigns it when due by PATCHing the
trunk's `rate_deck_id`; the previous deck id and the raw response are kept in
`data\assignments.jsonl` so the change can be rolled back. Inspect and manage the queue with:

```powershell
python dumm_e.py --list-assignments
python dumm_e.py --cancel-assignment 3
```

Re-scheduling a job that failed or was cancelled resets it (clears the error and retries); a job
that already succeeded stays done. Run the worker manually with:

```powershell
python dumm_e.py --run-scheduled
```

Install the hourly Windows Task Scheduler job once — **double-click `install.bat`**, or:

```powershell
.\install.bat
```

Remove it with `.\install.bat remove`. Check on it at any time — this reads Task Scheduler and exits
non-zero unless the worker is healthy:

```powershell
python scheduler.py status
```

```text
'Dumm-E Assignments': ran 45m ago
Next run: 2026-12-08T01:00:00
```

The control panel shows the same thing under **Worker** (`✓ ran 45m ago`, `⚠ has not run yet`,
`✗ last run failed (code 1)`, `✗ installed but disabled`), instead of a bare "installed" that stays
green even when every run is failing. Note the task is registered **interactive only**, so it runs
while you are logged in — on a machine that stays logged in, that is fine.

On a VPS, use cron instead:

```
0 * * * * cd /path/to/Dumm-E && .venv/bin/python dumm_e.py --run-scheduled >> logs/scheduler.log 2>&1
```

## Safety

- **Nothing is uploaded for an invalid deck** — a validation error stops the run before anything is
  created or uploaded.
- **Never a duplicate deck** — an existing deck with the same name is found, and you choose reuse or
  abort.
- **Warnings are shown, not hidden** — unusual prefixes and big rate moves are reported in the run log.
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
  PATCHes up to three times, and keeps the previous deck id for rollback.
- **Errors are readable** — a rejected login or a failed portal call prints a one-line message, not a
  traceback.

## Terminal output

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

## Tests

```powershell
python -m pytest -q
```

Fully offline: the portal is mocked in the CLI tests, and conversion runs on the fixtures in
`tests/fixtures/`.

## Layout

```
config.py     .env + paths + conversion defaults
ui.py         terminal presentation: alignment, colour, glyphs, spinner
dates.py      carrier date formats -> date / ISO string
cleaner.py    messy CSV/XLSX/ZIP -> clean string DataFrame
mapper.py     column aliases -> SBC template (+ prefix normalization)
validator.py  one _check_* per rule -> errors block, warnings inform
domain.py     shared vocabulary: Conversion, errors, deck naming, billing cycle
prompting.py  interactive prompts (and what "no human available" means)
inputs.py     named files, or scan the inbox drop folder
trunks.py     trunk selection: exact match or numbered menu
pipeline.py   offline orchestration: read -> convert -> validate -> write
report.py     the run log printed before anything is created
publish.py    create/reuse the deck and upload the CSV(s)
assignments.py  SQLite queue of scheduled deck assignments
scheduling.py   the assignment prompt (writes the queue)
worker.py       the due worker (assigns decks, retries, audits)
scheduler.py    install/remove the hourly Task Scheduler job
state.py        last-used choices (data/state.json)
portal.py     switch portal JSON API client (the only place with endpoints)
dumm_e.py     the Dumm-E CLI
run.bat       launcher: double-click (interactive) or --run-scheduled (worker)
install.bat   install/remove the hourly Task Scheduler job
inbox\              drop folder for carrier files (git-ignored)
inbox\converted\    converted / merged decks, ready to upload (git-ignored)
inbox\processed\    successfully uploaded originals (git-ignored)
data\               deck_responses.jsonl (git-ignored)
```

Switch API facts live in `docs/Learnings.md`; the build spec is in `AGENTS.md`.
