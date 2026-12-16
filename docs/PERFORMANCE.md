# Performance profiling (2026-12-16)

## How to see where time goes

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

## Baseline measured on the VPS (2026-12-15/16)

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

## Optimization guidance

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
