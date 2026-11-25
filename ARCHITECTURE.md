# Dumm-E architecture

A small, offline-first converter with a thin terminal front-end. Seven modules, one job:
turn carrier rate decks into the SBC template and upload them to the switch.

```
                 ┌──────────── dumm_e.py (CLI) ──────────────┐
                 │  pick files · pick trunk · prompt · confirm │
                 └───────┬───────────────────────────┬─────────┘
                         │                           │
              convert_files()                  create + upload
                         │                           │
                 ┌───────▼────────┐          ┌───────▼────────┐
                 │  pipeline.py   │          │   portal.py    │
                 │  orchestration │          │   JSON API     │
                 └──┬───┬───┬───┬─┘          └────────────────┘
                    │   │   │   │
             cleaner │   │   │  writes CSV
                     │   │   │
        ┌────────────▼┐ ┌▼──────────┐ ┌▼───────────┐
        │ cleaner.py │ │ mapper.py │ │validator.py│
        │ read clean │ │→ template │ │  checks    │
        └────────────┘ └───────────┘ └────────────┘
```

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | `.env` credentials, paths (`inbox/`, `inbox/converted/`, `data/deck_responses.jsonl`), conversion defaults (12/6, ISO dates, country code). |
| `cleaner.py` | `read_clean(path)` → DataFrame of strings. Handles zip, xlsx, UTF-8 BOM, UTF-16, `cp1252`, `#` comment lines (including a header written as a `#` line), blank `,,,` rows, Excel numeric cells (`1201200.0` → `1201200`). Rejects rows with extra non-empty fields. |
| `mapper.py` | Alias table → template. Normalises prefixes (bare 6-digit NPANXX get `1` prepended), forces `destination=NANPA`, fills `indeterminate_rate=MAX(inter,intra)` where blank, `connect_fee=0`, `init_duration`/`increment` defaults, parses effective dates to ISO. |
| `validator.py` | Vectorised checks → `list[Issue]`. Errors (bad/duplicate prefix, bad/empty rate, bad int field, bad date, header mismatch) block upload; warnings (prefix length, missing date) are reported. |
| `pipeline.py` | `convert_files(paths, ...)` — reads, prompts (billing cycle, merge, effective date), converts, validates, writes CSV(s). Returns a `Conversion`. No network. |
| `portal.py` | The only module with portal URLs. Login, list carriers/trunks/decks, find a deck by name, create a deck (`lrn_billing=true`), upload a CSV via the async import job and poll it, delete a deck (orphan cleanup). |
| `dumm_e.py` | CLI: argument parsing, trunk menu, run log, deck create + upload, response persistence. |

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
   A validation error stops the run before this step; there is no separate dry-run stage. If an upload
   fails, a deck created **in this run** is deleted so it is never left empty on the switch (a reused
   pre-existing deck is left alone).

## Portal API (all under `{PORTAL_BASE_URL}/api/admin/v1/`)

| Method | Path | Used for |
|---|---|---|
| POST | `session/login` | cookie session |
| GET | `carriers?limit&offset` | carrier names |
| GET | `carrier-trunks?limit&offset` | trunk menu |
| GET | `rate-decks?limit&offset` | duplicate-name check |
| POST | `rate-decks` | create deck (`lrn_billing: true`) |
| DELETE | `rate-decks/{id}` | remove a deck left empty by a failed upload |
| POST | `rate-decks/{id}/rates/import` | multipart upload (field `file`) → 202 + job id |
| GET | `jobs/{id}` | poll the import job until `done` |

Details and sample payloads: `docs/Learnings.md`.

## Tests

`tests/` is fully offline. `test_convert.py` covers cleaner/mapper/validator on the real fixtures;
`test_pipeline.py` covers the conversion flow (prompts injected via `ask`); `test_portal.py` mocks the
HTTP session for pagination and retry; `test_dumm_e.py` mocks `Portal` for the create/upload paths.
`conftest.py` redirects `DECK_RESPONSES` and `CONVERTED_DIR` into `tmp_path`.
