# Dummy — Rate Deck Automation Agent (Implementation Plan)

## 1. Purpose

We are a VoIP carrier interconnected with many upstream carriers. Each carrier
sends rate decks (CSV) by email on their own schedule. Today a human forwards
that email to an employee who manually "updates the rate deck" in the SBC
switch portal. **Dummy** automates that job end-to-end:

> email → download CSV → convert to switch format → create rate deck →
> upload rates → assign deck to trunk → activate at a scheduled UTC time.

## 2. Current working directory (cleanup needed)

Present files:

- `.env` — portal credentials (keep)
- `BTCL_TNT_TRUNK_11_06_2026_rates.csv` — switch format reference (keep)
- `InstaCall_ICRA_23599_E20261113_USA_ExtDom.csv` — carrier example (keep)
- `BLC_Silver_Q4_2026_11_12.csv` — carrier example (keep)
- `InstaCall_ICRA_TRUNK_11_13_2026_rates.csv` — generated output (move)
- `BLC_Silver_TRUNK_11_12_2026_rates.csv` — generated output (move)
- `convert_rate_deck.py` — conversion logic (keep, will be absorbed)
- `switchportal_rate_deck.py` — create-deck script (keep, will be absorbed)
- `explore_switchportal_api.py` — one-off exploration (move/archive)
- `Learnings.md` — API reference (keep, move under `docs/`)
- `__pycache__/` — remove

### Cleanup actions

1. `git init`, create branch **`engine`** (the repo does not exist yet).
2. Create folders: `dummy/` (app), `docs/`, `samples/`, `scripts/`.
3. Move generated CSVs → `samples/`; move `Learnings.md` → `docs/`;
   move `explore_switchportal_api.py` → `scripts/`; remove `__pycache__/`.
4. Write this plan to `plan.md` in the project root (single source of truth).

## 3. Architecture (Dummy v1 — local Windows)

Stack: **Python 3.14 + requests + SQLite + Flask (local web dashboard) +
DeepSeek (optional LLM for column mapping) + `.bat` launcher.**

Windows-first, double-click to start, interaction happens on a browser
dashboard (not the terminal). Terminal is used only to print the local URL.

Components:

1. **Email reader** — IMAP inbox: fetch forwarded emails, extract CSV
   attachments and/or download links. (`imaplib` + `email` stdlib.)
2. **Switch client** — wraps the portal admin API (auth, carriers/trunks,
   create deck, upload rates, job polling).
3. **Converter** — carrier CSV → switch CSV (rules + DeepSeek fallback).
4. **Store** — SQLite, single local DB holding carriers, trunks, decks,
   files, jobs, assignments.
5. **Dashboard** — Flask web app: upload/mapping, upload-vs-assign steps,
   UTC activation scheduling, job/import status.
6. **Scheduler** — background thread checks the DB for due assignments and
   fires the activation at the scheduled UTC time.

### VPS consideration

On a VPS nobody watches stdout, so Dummy logs to **files** (`logs/dummy.log`)
and exposes status via the dashboard + SQLite. The dashboard is the primary
output surface in both local and VPS modes; CLI prints only are avoided.

## 4. Switch API contract (already verified)

- Base: `https://switchportal.instacall.digital`, prefix `/api/admin/v1`.
- **Auth:** `POST /api/admin/v1/session/login` with
  `{"username","password"}` → sets `__Host-nx_adm` cookie. (Alt:
  `Authorization: Bearer nvx_adm_...`.)
- **Create deck:** `POST /api/admin/v1/rate-decks` with
  `{name, type, currency, mode, description, enabled, lrn_billing}` → `201`
  `{id, name, reload_pushed}`. Name = `[Carrier] [Trunk] [Date MM/DD/YYYY]`,
  and **`lrn_billing` must be true**.
- **Upload rates (CSV):** `POST /api/admin/v1/rate-decks/{id}/rates/import`,
  multipart field **`file`** → `202` job, poll `GET /api/admin/v1/jobs/{id}`
  until `state == "done"`; result has `imported`/`errors`/`replaced`.
- **Single/bulk rates:** `POST .../rates` (JSON, `prefix` required, money is
  numeric) and `POST .../rates/bulk` (`{"rows":[...]}`).
- **Carriers/trunks:** parse `https://switchportal.instacall.digital/carriers`
  (boxes with `Trunks` links `carrier_trunks.php?id=X`) — plain `requests`
  scraping is enough; no Playwright needed for discovery.
- **Template:** `rate_deck_upload.php?id=37&template=1`.

## 5. Conversion rules (carrier CSV → switch CSV)

Switch columns (order matters):
`Prefix, Destination, Inter Rate, Intra Rate, Indeterminate Rate, Connect Fee,
Init Duration, Increment, Grace Time`

Mapping:

| Switch column      | Source                                                  |
|--------------------|---------------------------------------------------------|
| Prefix             | carrier (normalize 6-digit NPA-NXX → prepend `1`)       |
| Destination        | always `NANPA`                                          |
| Inter Rate         | carrier                                                 |
| Intra Rate         | carrier                                                 |
| Indeterminate Rate | carrier, else `MAX(inter, intra)`                       |
| Connect Fee        | template default (`0.000000`)                           |
| Init Duration      | default `12`                                            |
| Increment          | default `6`                                             |
| Grace Time         | **blank** (empty)                                       |

- **Short prefixes** (fewer than 7 digits after normalization) are **flagged
  for human review**, not silently uploaded (template samples are 4-digit but
  the validator wants 7-digit NPANXX).
- **DeepSeek** (`deepseek-chat`) is used to (a) parse carrier/trunk/date from
  arbitrary filenames and (b) map unknown carrier headers → switch columns.
  Needs `DEEPSEEK_API_KEY` in `.env`.

## 6. SQLite schema (initial)

- `carriers(id, name, switch_id, UNIQUE(name))`
- `trunks(id, carrier_id, name, switch_trunk_id, UNIQUE(carrier_id,name))`
- `rate_decks(id, switch_deck_id, carrier, trunk, name, effective_date,
  status, created_at)`
- `files(id, filename, path, carrier, trunk, detected_date, status)`
- `jobs(id, switch_job_id, deck_id, kind, state, result_json, created_at)`
- `assignments(id, deck_id, trunk_id, scheduled_at_utc, status, fired_at)`

## 7. End-to-end workflow

1. **Ingest** — read inbox / watch a local `inbox/` folder; download CSV.
2. **Detect** — parse filename → carrier, trunk, effective date (DeepSeek if
   not parseable by rules).
3. **Match** — compare against trunks in SQLite (seeded from the switch).
   Ambiguous/missing trunk → surface on dashboard for human decision.
4. **Convert** — run converter → switch-format CSV.
5. **Create deck** — `POST /rate-decks` with the trunk+date name, LRN billing
   on; store returned `{id, name, reload_pushed}`.
6. **Upload (step 1)** — `POST .../rates/import` with the converted CSV;
   poll the job; record `imported`/`errors`.
7. **Assign (step 2)** — map deck → trunk (separate explicit action, never
   auto-merged with upload).
8. **Schedule** — user sets a UTC activation time on the dashboard.
9. **Activate** — scheduler fires the assignment at that time.

The **upload** and **assign** steps stay separate by design (two dashboard
buttons, two DB records).

## 8. Dashboard (the primary UI)

Local Flask app, launched by a double-click `.bat` that starts the server and
opens `http://127.0.0.1:5000`. Pages:

- **Inbox/Files** — incoming rate decks + detected metadata + status.
- **Mapping** — resolve trunk matches (human override when unclear).
- **Convert** — preview converted rows before writing.
- **Decks** — created rate decks + upload status + job progress.
- **Assign** — pick deck + trunk, set UTC activation time.
- **Logs** — tail of `logs/dummy.log`.

No CLI interaction; all decisions on the dashboard.

## 9. Resolved decisions & remaining open items

Resolved:
- `grace_time` → blank.
- `init_duration=12`, `increment=6` → keep as defaults.
- No CAPTCHA on upload.
- Carrier discovery via `requests` scraping `/carriers`, not Playwright.
- Indeterminate Rate default → `MAX(inter, intra)`.

Still open:
- Portal IP restriction — must be tested when Dummy runs from a VPS.
- Need one **real full carrier deck** for final acceptance test.
- Email mailbox credentials / IMAP host for the inbox Dummy reads.

## 10. Build order (milestones)

1. `git init` + `engine` branch + directory reorganization + write `plan.md`.
2. `switch_client.py` (auth, carriers/trunks, create deck, upload, job poll).
3. `converter.py` (rules + DeepSeek fallback) + unit tests on the two samples.
4. `store.py` (SQLite schema + seed trunks from the switch).
5. Email ingestion module (IMAP + attachment/link extraction).
6. Flask dashboard + `.bat` launcher.
7. Two-step upload/assign + UTC scheduler + file logging.
8. End-to-end run with `BTCL TNT TRUNK` as the test trunk.

## 11. Final Core Engine — how I'll build it

### Current state (done + verified)

The folder-first engine is complete and the portal client is **`requests`-based
(no Playwright/Chromium)**: `engine.py sync/scan/map/run/upload/assign`, the
localhost dashboard (`engine_web.py` + `start.bat`), SQLite (`store.py`),
conversion (`cleaner/mapper/validator`), DeepSeek column mapping
(`mapping_agent.py` / `email_llm.py`), trunk matching (`trunk_matcher.py`).
`pytest` → **200 passed**; live create → upload → read → delete verified.

Corrections to earlier notes: the dashboard stack is **FastAPI + Jinja** (not
Flask), and carriers/trunks come from the **JSON API**
(`/api/admin/v1/carriers`, `/api/admin/v1/carrier-trunks`), not HTML scraping.

### Remaining work to reach the "final" spec

Two gaps vs. the latest Core Engine notes:

**A. Deck naming → `[Carrier] [Trunk] [MM/DD/YYYY]`** (e.g. `BTCL TNT 11/14/2026`)

1. `config.py` — change `DECK_NAME_DATE_FORMAT` default `%m_%d_%Y` → `%m/%d/%Y`.
2. `upload.py build_deck_name()` — strip a trailing `TRUNK`/`Trunk` word from
   the trunk name before appending the date, so `BTCL TNT TRUNK` →
   `BTCL TNT 11/14/2026`.
3. `engine.py convert_job()` — the deck *name* keeps slashes, but the converted
   CSV *filename* must be filesystem-safe, so sanitize `/` → `_` when writing
   `data/…/<deck_name>.csv`.

**B. UTC scheduled activation** (assign the deck at a user-set UTC time)

1. `store.py` — add `scheduled_at_utc TEXT` to `deck_jobs` (same ALTER-migration
   pattern already used there).
2. `engine.py`
   - `schedule_activation(store, job_id, utc_iso)` — validate + persist the UTC
     time on an `uploaded` job (a future `scheduled_at_utc` = "scheduled";
     status otherwise stays `uploaded`).
   - `activate_due(store, portal)` — find `uploaded` jobs where
     `scheduled_at_utc <= now_utc` and run the existing `assign_job` on them.
   - CLI: `python engine.py schedule --job N --at "<ISO UTC>"` and
     `python engine.py activate` (fire anything due).
3. `engine_web.py` — add a **Schedule activation** form on uploaded rows
   (`POST /schedule/{job_id}` with a UTC datetime) and a background thread that
   calls `activate_due` every 60s so the dashboard fires it automatically.

### Verification

- Extend the offline tests: `build_deck_name` strips `TRUNK` + slash date;
  `schedule_activation` + `activate_due` (with `FakePortal`) fire only when due.
- Live: on `BTCL TNT TRUNK`, upload a small deck, schedule activation ~1–2 min
  in the future, and confirm the engine assigns it at that time (and skips it
  before then).
