# Dumm-E Dashboard — Project Plan (Lightweight Web UI)

> Companion to `PROJECT_PLAN.md`. Same audience (AI coding agent or human engineer), same rules.
> **Precedence:** if this file conflicts with `PROJECT_PLAN.md` invariants (section 2 there), the invariants win. Read `PROJECT_PLAN.md` sections 0–6 and 9 first.
> The dashboard is built incrementally alongside the main milestones (mapping in section 11).

---

## 0. Agent rules for this plan

1. **No SPA, no JS build step, no node/npm.** Server-rendered HTML (Jinja2) + HTMX + plain CSS. Total custom JS must stay under ~150 lines.
2. **Vendor all assets** under `dummy/web/static/` (HTMX pinned version, no CDN). The dashboard must work on a server with no outbound access to third-party hosts.
3. **Routes are thin.** A route parses input, calls a function in `dummy/services/`, and renders a template. No SQL in routes or templates. No portal calls from the web process (see 2.2).
4. **The web process never performs mutating switch operations.** It only changes database state (approve, schedule, request rollback, enqueue a command). The worker executes. This keeps the web UI crash-safe and makes the UI testable without a portal.
5. **Every POST requires CSRF validation and an authenticated session.** Every route except `/login` and `/healthz` requires auth. There is a test enforcing this (section 9).
6. **Everything that displays a time shows UTC explicitly** (`2026-12-15 14:30 UTC`). Never show local time. Never accept local time input.
7. **Use semantic HTML first**; add attributes/classes only as needed. Must work at 360px width and with keyboard only.
8. Do not add dependencies beyond section 3. Ask before adding any.

---

## 1. Goals and non-goals

### Goals
- One browser dashboard where an operator can: upload decks, see and fix what Dumm-E understood, review conversion and rate diff, approve, schedule UTC activation, watch progress, roll back, manage learned mappings, and read the audit log.
- Fast on a small VPS (page weight < 100 KB excluding data; no client-side rendering of big tables).
- Safe by design: dangerous actions are explicit, confirmed, and impossible to trigger by accident or CSRF.
- Clear at a glance: what needs me *now*? (a queue sorted by attention required).

### Non-goals (v1)
Multi-user roles, 2FA in-app (use network-level protection), WebSockets/SSE, charts, theming settings, i18n, in-browser CSV editing, real-time collaboration. Mobile *apps* (responsive web only).

---

## 2. Architecture

### 2.1 Placement
Same repo, same package. The dashboard is the `web` process from `PROJECT_PLAN.md` section 3.1.

```
dummy/
  services/                 # shared by web + CLI + worker; pure Python, DB access here
    queue.py                # list/filter jobs, "needs attention" ordering
    jobs_view.py            # job detail assembly (understood fields, validation, preview refs)
    diff_view.py            # paginated diff queries
    approvals.py            # approve/reject (DB-state only)
    scheduling.py           # create/cancel/replace schedule rows (DB-state only)
    commands.py             # enqueue worker commands (sync_trunks, retry_job, rollback)
    learning.py             # aliases/profiles list, enable/disable, keep/disable prompts
    audit.py                # filtered event queries
    health.py               # worker heartbeat, DB status, disk space
  web/
    app.py                  # FastAPI app factory, middleware, exception handlers
    deps.py                 # auth dependency, csrf dependency, db connection per request
    security.py             # password check (scrypt), sessions, CSRF tokens, headers, login throttle
    routes/
      auth.py  queue.py  upload.py  jobs.py  diff.py  schedule.py
      learning.py  audit.py  trunks.py  system.py
    templates/
      base.html  login.html  _macros.html
      queue/  upload/  job/  learning/  audit/  trunks/  partials/
    static/
      app.css  htmx.min.js (pinned)  upload.js  favicon.svg
```

### 2.2 Web ↔ worker contract (database only)
The web process and worker never call each other. Communication:

| Operator action | Web does (DB only) | Worker does |
|---|---|---|
| Upload files | Archive files, create `jobs` row `received`, `job_files` rows | Extract → map → convert → validate → diff → `ready_for_review` / `needs_input` |
| Approve | Set `approved_by/at`, `deck_type`, status `approved` (after acknowledging warnings) | Create deck → upload → verify rows → `uploaded` |
| Schedule | Insert `schedules` row (`pending`) | Activate at due time → readback → `active` |
| Cancel schedule | Set schedule `cancelled` (if still `pending`) | Nothing |
| Rollback | Insert `commands` row `{kind:'rollback', job_id, reason}` | Execute rollback, verify, `rolled_back` |
| Sync trunks | Insert `commands` row `{kind:'sync_trunks'}` | Run sync, write `trunks` |
| Retry failed step | Insert `commands` row `{kind:'retry_job', job_id}` | Re-run `advance_job` |

**New migration `002_dashboard.sql`:**

```sql
CREATE TABLE commands (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                       -- sync_trunks|retry_job|rollback
  job_id INTEGER REFERENCES jobs(id),
  payload_json TEXT,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending|running|done|failed
  requested_by TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  finished_at TEXT,
  result_json TEXT
);
CREATE INDEX idx_commands_pending ON commands(status, id);

CREATE TABLE job_diff_rows (                -- written by worker; read by web, paginated
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  prefix TEXT NOT NULL,
  change TEXT NOT NULL,                     -- new|removed|increase|decrease|unchanged_rate_changed_terms
  old_inter TEXT, new_inter TEXT,
  old_intra TEXT, new_intra TEXT,
  old_indet TEXT, new_indet TEXT,
  pct_inter TEXT,                           -- Decimal as text, signed
  PRIMARY KEY (job_id, prefix)
);
CREATE INDEX idx_diff_job_change ON job_diff_rows(job_id, change);

CREATE TABLE job_validation_findings (      -- written by worker
  id INTEGER PRIMARY KEY,
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  file_id INTEGER REFERENCES job_files(id),
  severity TEXT NOT NULL,                   -- error|warning
  code TEXT NOT NULL,
  message TEXT NOT NULL,
  row_refs_json TEXT,
  acknowledged_by TEXT, acknowledged_at TEXT
);

CREATE TABLE job_diff_summary (
  job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
  active_deck_id INTEGER,
  counts_json TEXT NOT NULL,                -- {new,removed,increase,decrease,unchanged}
  avg_change_pct_json TEXT,                 -- per rate column
  billing_terms_changed INTEGER NOT NULL DEFAULT 0,
  computed_at TEXT NOT NULL
);
```

Rate values are stored as text to preserve `Decimal` precision (invariant I2). The web layer formats them for display with `Decimal`, never `float`.

### 2.3 Why no portal calls from web
The diff and active-deck lookups happen in the worker during processing, and results are stored. The browser therefore shows a consistent snapshot, the page never blocks on the switch, and a switch outage cannot take the dashboard down. The UI shows `computed_at` and offers "Recompute" (enqueues `retry_job`).

---

## 3. Stack

| Concern | Choice |
|---|---|
| Server | FastAPI + Uvicorn (already in the main plan) |
| Templates | Jinja2, autoescape on |
| Interactivity | HTMX (pinned, vendored); a small vanilla `upload.js` for drag-and-drop |
| Styling | One hand-written `app.css` (< 8 KB), CSS variables, system font stack, light/dark via `prefers-color-scheme` |
| Forms | `python-multipart` for uploads |
| Sessions | Signed cookie via Starlette `SessionMiddleware` (`itsdangerous`) |
| Password hashing | stdlib `hashlib.scrypt` (no extra dependency); `python -m dummy.cli hash-password` generates `WEB_PASSWORD_HASH` |
| Tests | `pytest` + FastAPI `TestClient` |

No Tailwind, no Bootstrap, no icon font (use inline SVG sparingly or text labels), no chart library.

---

## 4. Security requirements

- **Auth:** single operator. Credentials from `.env` (`WEB_USERNAME`, `WEB_PASSWORD_HASH`). Constant-time compare. Login throttle: max 5 failed attempts per IP per 15 minutes (in-memory counter is acceptable), then HTTP 429.
- **Session cookie:** `HttpOnly`, `SameSite=Strict`, `Secure` when `WEB_COOKIE_SECURE=1` (default on in production), 12-hour lifetime, rotated on login.
- **CSRF:** per-session token. Rendered once in `<meta name="csrf-token">` and sent by HTMX via `hx-headers` on `<body>` as `X-CSRF-Token`; also a hidden `csrf_token` field in classic forms. Server rejects POST/PUT/DELETE without a valid token (HTTP 403).
- **Headers on every response:** `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `Cache-Control: no-store` on authenticated pages.
  - No inline `<script>` or inline event handlers anywhere. Add `<meta name="htmx-config" content='{"includeIndicatorStyles": false}'>` so HTMX doesn't inject inline styles.
- **Uploads:** size cap (`MAX_UPLOAD_MB`, default 50), extension whitelist (`.csv`, `.xlsx`, `.zip` later), sanitized stored filename (SHA-256 prefix + safe name), never serve archived files back with a guessable path; downloads go through an authenticated route with `Content-Disposition: attachment`.
- **Output encoding:** Jinja autoescape on. Any value originating from a carrier file or email (carrier names, headers, cell values, subjects) is untrusted text; render it as text only. In CSV downloads, apply the formula-injection guard from `PROJECT_PLAN.md` 4.2 #10.
- **Network:** document in the README that the app should sit behind WireGuard/Tailscale or a Caddy IP allowlist with TLS. The app itself serves HTTP on localhost.
- **Dangerous actions** (approve, schedule replacement, rollback) require a confirm step (section 7) and are rate-limited to one in-flight per job (disable button + server-side status check).

---

## 5. Design system (tiny)

- **Layout:** top bar (app name, worker status pill, user, logout); left nav collapses to a top menu on narrow screens; main content max-width ~1100px.
- **Tokens (CSS variables):** `--bg, --surface, --text, --muted, --border, --accent, --ok, --warn, --danger, --info`; spacing scale 4/8/12/16/24/32; radius 6px; font: `system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`; monospace for prefixes, rates and IDs.
- **Status badges:** always text + color (never color alone):
  `received` (grey), `needs_input` (amber), `ready_for_review` (blue), `approved` (blue outline), `uploaded` (teal), `scheduled` (purple), `active` (green), `failed` (red), `rolled_back` (dark grey).
- **Attention ordering in the queue:** `needs_input` and `failed` first, then `ready_for_review`, then `scheduled`/`uploaded`, then the rest.
- **Tables:** sticky header, right-aligned numbers, monospace digits, horizontal scroll container on small screens. **Large tables are always server-side paginated** (default 100 rows, max 500) with sort and filter via query parameters.
- **Numbers:** rates shown with full stored precision, percentages to 2 decimals, thousands separators for counts.
- **Feedback:** inline banners (`role="status"` / `role="alert"`); no toast libraries; no `alert()`.
- **Accessibility:** WCAG AA contrast, visible focus rings, labels bound to inputs, `aria-live="polite"` on polled status regions, tables with `<caption>`/`scope`, all actions reachable by keyboard.

---

## 6. Routes

All HTML routes return full pages unless noted; routes ending `/partial/...` return fragments for HTMX swaps. All require auth unless marked **public**.

| Method | Path | Purpose |
|---|---|---|
| GET | `/login` **public** | Login form |
| POST | `/login` **public** | Authenticate (throttled) |
| POST | `/logout` | End session |
| GET | `/healthz` **public** | `{"status":"ok"}` for monitors (no sensitive data) |
| GET | `/` | Redirect to `/queue` |
| GET | `/queue` | Job list with filters (`status`, `trunk`, `q`, `page`) |
| GET | `/queue/partial/rows` | Table body fragment (HTMX poll, every 10s) |
| GET | `/upload` | Upload page (trunk selector + dropzone) |
| POST | `/upload` | Create job(s) from files; redirect to `/jobs/{id}` |
| GET | `/jobs/{id}` | Job detail (tabs below) |
| GET | `/jobs/{id}/partial/status` | Status/progress panel (poll; see 7.3) |
| GET | `/jobs/{id}/understood` | "What I Understood" tab |
| POST | `/jobs/{id}/understood` | Save operator-confirmed/edited fields (carrier, trunk, date, cycle) → re-queue |
| GET | `/jobs/{id}/mapping` | Column-mapping editor for unknown headers (M8) |
| POST | `/jobs/{id}/mapping` | Save confirmed mapping (→ `header_profile`) |
| GET | `/jobs/{id}/preview` | Conversion preview (paginated rows + findings) |
| GET | `/jobs/{id}/diff` | Diff summary + table (paginated/sortable/filterable) |
| GET | `/jobs/{id}/diff.csv` | Download full diff (authenticated, injection-guarded) |
| GET | `/jobs/{id}/files/{file_id}` | Download an original/converted file |
| POST | `/jobs/{id}/approve` | Approve (deck type + warning acknowledgements) |
| POST | `/jobs/{id}/reject` | Reject with reason |
| POST | `/jobs/{id}/schedule` | Create/replace schedule (UTC) |
| POST | `/jobs/{id}/schedule/cancel` | Cancel pending schedule |
| POST | `/jobs/{id}/rollback` | Enqueue rollback command (typed confirmation) |
| POST | `/jobs/{id}/retry` | Enqueue `retry_job` (for `failed`/`needs_input`) |
| GET | `/trunks` | Synced trunks, active deck, last sync |
| POST | `/trunks/sync` | Enqueue `sync_trunks` |
| GET | `/learning` | Aliases and header profiles |
| POST | `/learning/alias/{id}/toggle` | Enable/disable alias |
| POST | `/learning/profile/{id}/toggle` | Enable/disable header profile |
| GET | `/audit` | Filterable audit log (`job`, `actor`, `action`, date range) |
| GET | `/system` | Worker heartbeat, DB size, disk space, version |

POST routes respond with a redirect (classic forms) or an HTMX fragment (`HX-Request` header) that replaces the relevant panel, so everything also works without JS except drag-and-drop and polling.

---

## 7. Screens and behavior

### 7.1 Global shell
- **Worker status pill** in the top bar: green "Worker OK" if heartbeat < 2 min; amber if 2–5 min; red "Worker down" if older (from `settings.worker_heartbeat`). When red, a persistent banner appears on every page: "Worker not responding — approvals and activations will not run."
- Pending-attention counter in the nav (`needs_input + failed + ready_for_review`).

### 7.2 Queue (`/queue`)
- Columns: ID, Created (UTC), Source, Carrier, Trunk, Effective date, Status badge, "Next action" link (e.g. *Review*, *Fix mapping*, *Schedule*, *View*).
- Filter bar: status multi-select (default = attention statuses), trunk, free text (carrier/file name). Filters live in the query string.
- Body polls `/queue/partial/rows` every 10s (`hx-trigger="every 10s"`), preserving filters. Polling pauses when the tab is hidden (HTMX `hx-trigger="every 10s [document.visibilityState==='visible']"` is not CSP-safe with inline filters; instead use `htmx.config` default and accept polling—the cost is trivial).

### 7.3 Job detail (`/jobs/{id}`)
Header: job ID, status badge, carrier/trunk/effective date, deck name (if requested), created time, "AI used" badge when applicable.
Below the header, a **status/progress panel** (polled every 5s via `/jobs/{id}/partial/status`) showing a step list:

`Received → Understood → Converted → Validated → Reviewed → Approved → Deck created → Uploaded & verified → Scheduled → Activated & verified`

The current step is highlighted; failed steps show the reason from `failure_reason` and a **Retry** button (if retryable). **Polling stops** when the job reaches a terminal or waiting state (`ready_for_review`, `needs_input`, `scheduled`, `active`, `failed`, `rolled_back`): the endpoint returns HTTP 286, which HTMX treats as "stop polling".

Tabs (separate routes, linkable): **Understood**, **Mapping** (only when needed), **Preview**, **Diff**, **Files**, **History** (audit rows for this job).

A single **primary action** button appears based on status, never more than one primary:
| Status | Primary action |
|---|---|
| `needs_input` | "Fix what's missing" (goes to Understood or Mapping) |
| `ready_for_review` | "Review & approve" (scrolls to the Approve panel) |
| `uploaded` | "Schedule activation" |
| `scheduled` | "View schedule" (cancel/replace as secondary) |
| `active` | (none; secondary "Rollback") |
| `failed` | "Retry" (and "View reason") |

### 7.4 What I Understood (`/jobs/{id}/understood`)
Table: **Field | Value | Source | Confidence | Action**. Fields: carrier, trunk, effective date, billing cycle, deck type, timezone text, original filenames. Source badges: `email`, `filename`, `csv`, `trunk default`, `operator`.
- Each editable field shows an inline edit form (HTMX swap). Saving sets source = `operator`, confidence = 1.0, and re-queues the job.
- **Billing cycle must be explicitly confirmed** (checkbox "Confirm 12/6" or "Confirm 6/6") before the job can leave `needs_input`.
- Trunk field is a dropdown of synced trunks (value = switch trunk ID, label = carrier + trunk name).
- When an operator maps an unfamiliar alias, show a checkbox "Remember this for future files from `<sender domain / carrier>`" (default on) which creates a scoped `trunk_alias`. There is no option to save globally.

### 7.5 Column mapping (`/jobs/{id}/mapping`, M8)
Shows the first 10 rows of the carrier file, and for each target column (`prefix, inter_rate, intra_rate, indeterminate_rate, connect_fee`) a dropdown of source columns (plus "none"). Optional transforms: strip currency symbol, rate scale (e.g. cents→dollars) — each previewed live on a few sample rows (server-rendered via HTMX on change). "Confirm & remember" saves a `header_profile` and re-queues. After M9, an "AI suggestion" banner pre-fills the dropdowns, clearly labeled *suggestion — confirm each column*.

### 7.6 Conversion preview (`/jobs/{id}/preview`)
- Summary cards: rows in, rows out, duplicates removed (none silently: duplicates are errors), billing cycle → `init_duration/increment`, effective date.
- **Findings list** (from `job_validation_findings`): errors (red, block approval) and warnings (amber, each needs acknowledgement). Each finding expands to show affected row references with a "show rows" link.
- Paginated preview table of the converted CSV (default 100 rows; jump to first/last/page). For multi-file jobs, a file selector plus a clearly labeled **Merge / Upload separately** choice that states the consequence in plain words.

### 7.7 Rate diff (`/jobs/{id}/diff`)
- Header line: "Compared with deck **#{active_deck_id}** currently assigned to **{trunk}** on the switch (read {computed_at} UTC)". If the active deck could not be read, show a red banner and block approval (invariant I4).
- Summary cards: New, Removed, Increased, Decreased, Billing-term changes, average % change per rate column.
- Table with filter chips (All, New, Removed, Increase, Decrease), sort by % change or prefix, search by prefix, server-side pagination. Increases are highlighted (text + arrow icon + color).
- **Full-vs-Delta warning:** if new prefix count < `PREFIX_COUNT_FULL_WARN` × active prefix count, show a prominent amber banner and require acknowledgement at approval.
- "Download full diff (CSV)".

### 7.8 Approve / Reject panel
Appears on the job page only for `ready_for_review`.
1. Deck type radio: **Full replacement** / **Delta (partial changes)** — no default selected.
2. A checklist of every warning finding (all must be ticked). Errors disable the Approve button with an explanation.
3. Summary sentence the operator confirms: "Create deck `BTCL TNT 11/14/2026` for trunk `BTCL TNT TRUNK` with N rows, LRN billing ON."
4. **Approve** submits; the server re-checks status, errors, warnings, deck type, billing cycle confirmation; on success the status panel starts polling. **Reject** requires a reason and (if the job created learned rows) shows the learning keep/disable prompt.

### 7.9 Schedule panel
Appears for `uploaded` (create) and `scheduled` (view/cancel/replace).
- Date and time inputs, labeled "UTC". A live echo (server-rendered via HTMX on change) shows `Will activate at 2026-12-16T02:00:00Z (in 11 h 20 m)`. A "now" reference shows the current UTC time.
- Confirm step displays: trunk, deck name and ID, previous active deck ID (what rollback will restore), UTC timestamp.
- If a pending schedule already exists on that trunk, the panel names it (job, time) and requires an explicit "Replace existing schedule" checkbox. Past times are rejected (minimum lead time: 2 minutes).
- **Cancel schedule** is available while `pending`; not once `running`.

### 7.10 Rollback
For `active` jobs. A secondary, red-outlined button opens a confirmation panel: shows the deck that will be restored, requires a reason (free text) and typing `ROLLBACK` to enable the button. Result progress appears in the status panel; outcome is recorded in History.

### 7.11 Learning (`/learning`)
Two tables with enable/disable toggles (HTMX row swap): trunk aliases (alias, scope domain/carrier, trunk, confirmed by/at, source job, active) and header profiles (carrier, fingerprint short, mapped columns summary, confirmed by/at, source job, active). Rows created by jobs that were rejected or rolled back are flagged "review needed". Nothing is deletable in the UI.

### 7.12 Trunks, Audit, System
- **Trunks:** list from `trunks` with carrier, active deck ID (as last read), `synced_at`, and a "Sync now" button (enqueues command; shows its status).
- **Audit:** table of `job_events` with filters (job, actor, action, date range), paginated, linking to jobs.
- **System:** worker heartbeat age, last tick time, pending commands, DB size, archive disk usage, free disk %, app version/commit, time sync note.

---

## 8. Frontend implementation notes

- **Base template** includes: CSS link, vendored `htmx.min.js` (with `defer`), meta tags for CSRF and htmx-config, `<body hx-headers='{"X-CSRF-Token": "{{ csrf_token }}"}'>`. (An `hx-headers` attribute is HTML, not inline script, so it is CSP-compatible.)
- **Fragments:** each panel that HTMX updates has a stable `id` and a corresponding `partials/*.html` template reused by both the full page and the fragment route, so there is one template per panel.
- **Polling stop:** polled endpoints return `286` when no longer needed.
- **Errors:** global handlers render `error.html` for 403/404/500 (with a request ID, no stack traces). HTMX requests that fail show an inline `role="alert"` banner via `htmx:responseError` handled in a tiny static JS file (no inline handler).
- **Upload dropzone (`upload.js`, ≤ 60 lines):** a `<label>`-wrapped `<input type="file" multiple>` works without JS; the script adds drag-and-drop highlighting, lists selected files with sizes, blocks files over the size cap client-side, and posts via `fetch` with progress, falling back to a normal form submit on failure.
- **Forms:** server-side validation; errors re-render the same template with messages next to fields; values preserved.
- **Dates/times:** parse input as UTC only; store ISO 8601 with `Z`.
- **Pagination helper:** one reusable macro `pager(page, pages, query)` in `_macros.html`; one reusable `table_sort_header` macro.
- **Template helpers (Jinja filters):** `utc(ts)` → `YYYY-MM-DD HH:MM UTC`; `dec(x, places=None)` → Decimal-safe string; `pct(x)`; `ago(ts)`; `status_badge(status)`.

---

## 9. Testing

Use `pytest` + FastAPI `TestClient`, a temporary SQLite database seeded with fixtures (jobs in every status, diff rows, findings, schedules, aliases, profiles), and **no portal**.

Required tests:
1. **Auth coverage:** parametrized over *every registered route*: unauthenticated request → redirect to `/login` (or 401), except the explicit public allowlist (`/login`, `/healthz`, static). A new route that forgets auth fails this test.
2. **CSRF:** every POST route returns 403 without a valid token and succeeds with one.
3. **Login throttle:** 6th failed attempt from one IP returns 429; correct password still works after the window (time mocked).
4. **State guards:** approve/schedule/rollback/retry endpoints reject invalid statuses (e.g. approving `needs_input`, scheduling a job that isn't `uploaded`, rolling back a non-`active` job) with 409 and a readable message; no DB change on rejection.
5. **Approval rules:** blocked when errors exist, when any warning is unacknowledged, when deck type is unset, when the billing cycle is unconfirmed, when the diff's active deck could not be read.
6. **Scheduling:** UTC echo correct; past/too-soon times rejected; second pending schedule for the same trunk is rejected unless "replace" is explicitly set, and replacement is atomic (old cancelled + new created in one transaction).
7. **Rollback:** requires reason + typed confirmation; inserts exactly one `commands` row; double-click doesn't create two.
8. **Polling:** `/jobs/{id}/partial/status` returns 200 for in-progress statuses and 286 for waiting/terminal ones.
9. **Pagination/sort/filter:** diff and preview queries return correct slices, never more than the max page size, and handle 100k-row fixtures in < 300 ms.
10. **Escaping:** a carrier name / header / cell containing `<script>`, `"><img onerror=…>`, and `=HYPERLINK(...)` renders escaped in HTML and is neutralized in CSV downloads.
11. **Headers:** CSP and security headers present on every response; no inline `<script>` in rendered pages (regex check).
12. **Decimal fidelity:** rates like `0.0070` render as stored; no float rounding artifacts.
13. **Template smoke:** every page renders without error for each job status.

Manual checklist (record results in the PR): keyboard-only walk-through of upload → approve → schedule; 360px viewport; dark mode; screen-reader labels on forms; browser back button after POST; worker-down banner.

Optional (not in default CI): one Playwright smoke test of the upload → approve flow against the fake portal.

---

## 10. Performance budget

- HTML page ≤ 100 KB (tables paginated); total static ≤ 60 KB gzipped (HTMX ≈ 14 KB, CSS ≈ 8 KB, JS ≈ 3 KB).
- Every authenticated page renders in < 150 ms server time on a small VPS with seeded data; diff/preview queries use indexes (`job_diff_rows`, `job_files`).
- Do not load whole decks into memory for display: read converted CSV pages by streaming with a byte-offset index (or load from a `job_preview_rows` table if simpler; keep the choice in `docs/DASHBOARD_NOTES.md`).
- SQLite connections: one per request, short transactions, WAL mode, `busy_timeout` (the worker is the other writer).

---

## 11. Milestones

Each dashboard milestone maps to the main plan so UI work never gets ahead of the backend it depends on.

### D0 — Shell, auth, security baseline (with M1)
Tasks: app factory, config, `security.py` (scrypt login, session cookie, CSRF, headers, throttle), base layout/CSS, login/logout, `/healthz`, error pages, `cli hash-password`, migration `002_dashboard.sql`, system page with heartbeat/banner.
Acceptance: tests 1, 2, 3, 11 pass; unauthenticated access impossible; worker-down banner appears when heartbeat is stale (simulated); Lighthouse-style manual check shows no CSP violations in the browser console.

### D1 — Queue, trunks, upload (with M3)
Tasks: queue with filters, status badges, attention ordering, polling rows; trunks page and sync command; upload page (trunk selector, dropzone, multi-file) writing archive + `job_files` + `jobs`.
Acceptance: uploading a golden CSV creates a job visible in the queue within one poll; duplicate SHA-256 shows a confirm prompt; oversize/bad-extension files are rejected with a clear message; test 13 (partial) passes.

### D2 — Job detail: status, Understood, Preview (with M3)
Tasks: job header, status/progress panel with 286 stop, Understood tab with inline edits and billing-cycle confirmation, Preview tab with findings and paginated rows, Files tab (authenticated downloads), History tab.
Acceptance: editing a field re-queues the job and records an audit row; findings display with row references; tests 8, 9 (preview), 10, 12 pass.

### D3 — Rate diff (with M3)
Tasks: diff summary cards, filterable/sortable/paginated table, active-deck-unreadable block, Full-vs-Delta banner, CSV download.
Acceptance: seeded 100k-row diff pages in < 300 ms; filters/sorts correct; banner triggers at the configured threshold; test 9 (diff) passes.

### D4 — Approve/Reject and progress (with M4)
Tasks: approval panel with deck-type radios, warning acknowledgements, summary sentence; reject with reason; retry; status panel steps through deck creation/upload/verify.
Acceptance: tests 4 and 5 pass; approving a job against the fake portal drives it to `uploaded` via the worker; a simulated row-count mismatch shows as `failed` with the reason and a Retry button.

### D5 — Schedule, cancel, rollback (with M5)
Tasks: schedule panel with UTC echo, replacement flow, cancel, rollback panel with typed confirmation, system page additions (pending commands).
Acceptance: tests 4, 6, 7 pass; end-to-end against the fake portal: schedule → worker activates → status shows `active` with readback verified → rollback restores the previous deck and the job shows `rolled_back`.

### D6 — Learning, mapping editor, audit (with M8; audit earlier if wanted)
Tasks: Learning page with toggles and "review needed" flags; column-mapping editor with live sample transforms; "Remember for this sender/carrier" option; Audit page with filters.
Acceptance: mapping an unknown carrier file in the UI and confirming it makes the next identical file skip `needs_input`; disabling a learned row restores the prompt; no global alias can be created from the UI; audit filters work.

### D7 — Email and AI surfaces (with M7 and M9)
Tasks: show email-sourced jobs (sender, subject, original chain, source links) in the job header and Files tab; "AI suggestion" banner in the mapping editor, with accept/ignore; `ai_calls` viewer (prompt, response, model, tokens, latency) on the History tab.
Acceptance: email jobs display recovered original sender and attachments; an AI proposal can only pre-fill the dropdowns and never auto-saves; prompt-injection text from a file/email is displayed escaped.

### D8 — Polish and handover
Tasks: accessibility pass, empty states and error copy, README "Operator guide" (upload → approve → schedule → rollback, with screenshots), `docs/DASHBOARD_NOTES.md` (decisions, known limits).
Acceptance: manual checklist (section 9) completed and recorded; all automated tests green; page-weight budget verified.

---

## 12. Open decisions (record answers in `docs/DASHBOARD_NOTES.md`)

1. **Preview storage:** stream the converted CSV by byte offsets vs. store rows in `job_preview_rows`. Default: stream with an offset index; switch to a table only if pagination is too slow.
2. **Polling vs. manual refresh on the queue:** default 10s polling; make the interval configurable.
3. **Typed-confirmation wording** for rollback/replace (default `ROLLBACK` / `REPLACE`).
4. **Timezone display aid:** UTC only in v1. A secondary "your local time" hint is explicitly deferred.
5. **Who is "operator" in the audit log:** v1 records the single configured `WEB_USERNAME`. If multi-user is added later, introduce a `users` table and roles in a separate plan.

---

## 13. Definition of done (dashboard v1)

From a browser, with no SSH access, an operator can: log in; upload carrier files; see what Dumm-E understood with sources; correct anything missing or wrong (including trunk and column mappings); review the conversion and the diff against the switch's real active deck; acknowledge warnings and approve with an explicit deck type; watch creation, upload and verification progress; schedule activation in UTC with a clear confirmation; cancel or replace schedules; roll back with a reason; manage learned mappings; read the audit log; and tell at a glance whether the worker is alive. The UI is keyboard-accessible, works on a phone, ships no third-party assets, enforces auth and CSRF on every state-changing route, and never calls the switch directly.
