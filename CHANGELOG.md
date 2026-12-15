# Changelog

## 3.0.0 — 2026-12-15

Production target: Linux VPS (`https://dumm-e.autovoiceintegration.com`) behind nginx/TLS, with
`dumm-e-web.service`, the continuous `dumm-e-worker.service`, and the nightly
`dumm-e-backup.timer`.

### Highlights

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

### Deferred / out of scope

- **D7 / M7 / M9:** email ingestion and AI mapping helper remain out of scope (CLI-first product;
  no email reader, no LLM).
- **Windows verification/handover:** skipped for the main branch — the Linux VPS is the production
  target. Windows Task Scheduler/tray scripts remain for local desktop use.

### Tests

1173 tests passing; `ruff check .` clean.
