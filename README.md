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

## Quick start (Linux / server)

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

### First run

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

Credentials live in `.env` and are edited by hand; there is **no in-app login**. That is deliberate:
a mistyped password must never overwrite a working one. The check is only applied to interactive
conversion runs: `--run-scheduled`, `--test-worker`, `--list-assignments`, `--status` and friends
report their own errors and are never blocked behind a prompt.

## Usage

**Double-click `run.bat`** (Windows) or run **`./run.sh`** (Linux). It opens a control panel:

```text
  ╭─ ◆ Dumm-E CLI v3.13.0 ─────────────────────────── [ control panel ] ╮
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

### Accepted file types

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

### Preview without uploading

`--dry-run` converts, validates and writes the converted CSV(s), prints the full Run Summary, and
then stops. It never creates a deck, uploads, schedules an assignment, archives a source, or logs
in to the portal:

```powershell
python dumm_e.py "tests\fixtures\BLC_Platinum_Plus_Q3_2026_11_02.csv" --dry-run --trunk "BTCL TNT TRUNK"
```

### Rate diff before upload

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

## Scheduled assignment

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

### Rolling back a change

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

### Run interval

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

### Checking it works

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

### Windows (optional desktop scripts)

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

### Linux (systemd)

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
`deploy/logrotate-dumm-e`. Every failure/rollback can
also notify one configured channel (`NOTIFY_CHANNEL` = `slack` / `discord` / `webhook` / `telegram`
or `none`; see `.env.example`). A pending assignment missed by more than
`ASSIGN_MAX_LATENESS_HOURS` (default 24h) is marked failed for review instead of firing late.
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
.venv/bin/python dumm_e.py --timing-report            # grouped timing summary (see docs/PERFORMANCE.md)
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
[`docs/PERFORMANCE.md`](docs/PERFORMANCE.md) for the current baseline and optimization notes.

If the host has no systemd at all, `install.sh` says so instead of failing obscurely, and you can
run the one-shot worker from cron:

```
0 * * * * cd /root/Dumm-E && .venv/bin/python dumm_e.py --run-scheduled >> logs/scheduler.log 2>&1
```

### Dashboard web shell

The dashboard serves `/login`, `/system` (worker heartbeat, DB, disk, version), `/dashboard`
(filterable, attention-ordered, HTMX-polled **Rate Activation Task** list; `/queue` still resolves),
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
trunk, optional effective date, optional billing cycle and files, then creates a `draft` task. The worker ignores drafts. Saving fields or mapping
only stores inputs; it never starts conversion. Click **Start processing** on the Inputs page to
queue conversion once; the rate diff runs once afterward. Later input edits mark the preview/diff
stale and require an explicit **Reprocess deck** click before approval unlocks. The workflow uses
dedicated task pages: **Inputs**, **Mapping**, **Review** (the approval form appears only when
nothing blocks it), **Schedule** and **Rollback**. The Review page shows blockers with fix links
instead of disabled approve controls when approval is not available. Tasks in safe local states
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
![Job task overview](docs/screenshots/job.png)
![Schedule activation page](docs/screenshots/schedule.png)
![Upload page with input fields](docs/screenshots/upload.png)
![Learning page](docs/screenshots/learning.png)
![System page with worker events](docs/screenshots/system.png)
![Mobile dashboard (390px)](docs/screenshots/mobile-queue.png)
![Mobile job detail (390px)](docs/screenshots/mobile-job.png)
![Dark mode system page](docs/screenshots/system-dark.png)

> The screenshots above were captured before later UI label/action updates (Queue/Jobs are now
> Dashboard/Rate Activation Tasks; Discard task and immediate activation are now available on
> task pages).

Accessibility and page-weight checks are recorded in
[`docs/ACCESSIBILITY_CHECKLIST.md`](docs/ACCESSIBILITY_CHECKLIST.md).

1. Add to `.env` (never commit):
   ```bash
   WEB_USERNAME="admin"
   WEB_PASSWORD_HASH="$(python dumm_e.py --hash-password)"   # prompts twice; prints the line
   WEB_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
   WEB_COOKIE_SECURE="1"
   ```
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

## Safety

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
`tests/fixtures/`. The suite currently has **1173 tests** and is clean under `ruff check .`.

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
scheduling.py   the assignment date + time prompt (writes the queue)
worker.py       the due worker (assigns decks, retries, audits, missed-schedule policy)
daemon.py       continuous dashboard worker: heartbeat, due assignments, command queue, JSONL logs
db.py           dashboard SQLite store + numbered migrations (migrations/*.sql)
learning.py     learned global column aliases + carrier-scoped profiles/transforms, scoped trunk aliases
backup.py       SQLite online backup, validation, rotation and verified restore
notify.py       failure/rollback notifications (Slack/Discord/webhook/Telegram, best-effort)
worker_log.py   structured JSONL worker events (logs/worker.jsonl) + system-page tail
web_log.py      structured web/security events (logs/web.jsonl), request IDs, redacted errors
admin_audit.py  append-only admin audit JSONL (task deletions, learning changes)
timing.py       JSONL timing telemetry + summarize() for /system and --timing-report
self_test.py    --self-test end-to-end scratch deck round trip on BTCL TNT TRUNK only
deck_retention.py  Dumm-E-owned switch deck retention (assigned + newest 4/trunk, dry-run safe)
retention.py    archive cleanup (unreferenced old files + local per-trunk deck pruning)
jobs.py         job state machine + audit events
commands.py     web -> worker command queue (sync_trunks, rollback)
health.py       worker heartbeat + system facts for the dashboard
directory.py    synced switch carriers/trunks
scheduler.py      install/remove the worker (Windows Task Scheduler / Linux service)
worker_schedule.py  interval -> schtasks args / systemd OnCalendar (Windows schedule)
worker_check.py     the read-only self-check behind --test-worker
session_lock.py     one lock held by the TUI/tray; gates scheduled runs on Windows
tray.py             Windows system-tray daemon (Open panel / Run Due / Quit)
setup_check.py      cold-start gate: credentials + inbox, checked before any prompt
systemd_timer.py  the Linux half: continuous systemd user service unit
state.py        last-used choices (data/state.json)
portal.py     switch portal JSON API client (the only place with endpoints)
webapp/       dashboard FastAPI app (auth, CSRF, headers, routes, Jinja templates, static assets)
deploy/       service/nginx templates + nightly backup service/timer
docs/screenshots/  current operator-guide captures (queue, job task, schedule, upload, system, mobile, dark)
dumm_e.py     the Dumm-E CLI
run.bat       launcher: double-click (interactive) or --run-scheduled (worker)
install.bat   install/remove the worker (Windows Task Scheduler)
run.sh        launcher for Linux/macOS (same arguments as run.bat)
install.sh    install/remove the worker (Linux continuous systemd user service)
inbox\              drop folder for carrier files (git-ignored)
inbox\converted\    converted / merged decks, ready to upload (git-ignored)
inbox\processed\    successfully uploaded originals (git-ignored)
data\               deck_responses.jsonl (git-ignored)
```

Switch API facts live in `docs/Learnings.md`; the build spec is in `AGENTS.md`; and
`IMPLEMENTATION_STATUS.md` records what is built, what is left, and what could come next.
