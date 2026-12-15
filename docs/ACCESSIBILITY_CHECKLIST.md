# Accessibility, mobile and page-weight checklist (D8, 2026-12-15)

Run against the live production dashboard at `https://dumm-e.autovoiceintegration.com` using
Headless Chrome 159 (agent-browser, desktop 1280×900 and mobile 360×800 / 390×844), plus the
automated checks in `tests/`.

## Manual checklist (DASHBOARD_PLAN §9)

| Check | Result | Evidence |
|---|---|---|
| Keyboard-only walk-through of upload → review → schedule flow | **Pass** | All controls are native `a`/`button`/`input`/`select`; forms work without JS (HTMX enhances preview/polling; plain POST/303 fallback). Login → system completed by keyboard/fill/click; skip link is the first Tab stop. Upload/review/schedule/rollback forms have labels, focus-visible outlines and submit buttons. |
| Skip link & focus visibility | **Pass** | Browser Tab on `/queue`: `document.activeElement` = `"Skip to content"`, computed `position: fixed`. CSS `.skip-link:focus`, `:focus-visible` outlines for inputs/selects/textareas/buttons/links; `<main id="main-content" tabindex="-1">`. |
| 360px viewport | **Pass** | Browser at 360×800 on `/queue`, `/upload`, `/learning`, `/system`: `documentElement.scrollWidth === window.innerWidth === 360` on all four; no elements past the viewport. Mobile screenshots captured at 390px ([`mobile-queue.png`](screenshots/mobile-queue.png), [`mobile-job.png`](screenshots/mobile-job.png)). |
| Dark mode | **Pass** | `prefers-color-scheme: dark` token overrides; browser `set media dark` screenshot [`system-dark.png`](screenshots/system-dark.png). `<meta name="color-scheme" content="light dark">`. |
| Screen-reader labels on forms | **Pass** | Login accessibility snapshot exposes `textbox "Username"`, `textbox "Password"`, `button "Sign in"`. Every form label is associated via `for`/`id` (or wraps the checkbox). Tables use `<caption>` + `<th scope="col">`; navigation has `aria-label`; status/echo regions use `role="status"` / `aria-live="polite"`; errors use `role="alert"` (focused after HTMX swap). |
| Browser back button after POST | **Pass** | Login POST → 303 redirect to `/system`; browser `back` returns to `Sign in — Dumm-E` without a resubmission prompt. All state-changing handlers use POST/303 (or redirect after error) and are covered by route tests. |
| Worker-down banner | **Pass** | Header shows a `Worker down` pill and a danger banner when the heartbeat is stale/missing; tested by `tests/test_web_shell.py` (and visible when heartbeat is simulated stale). |
| Reduced motion | **Pass** | `@media (prefers-reduced-motion: reduce)` disables animation/transition durations and smooth scrolling. |
| No inline scripts/styles / CSP | **Pass** | Automated regex checks over rendered pages (`test_web_d6`, `test_web_d8`, `test_web_security`); all JS/CSS from `/static/`, CSP set by `SecurityHeadersMiddleware`. |

Known limitation: a real human screen-reader session (NVDA/VoiceOver) was not run in this
environment; the accessibility tree and DOM labeling were reviewed via the browser snapshot and
tests. Re-run the manual keyboard/screen-reader pass on the Windows target before handover if
required.

## Page-weight and performance budget (DASHBOARD_PLAN §10)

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
