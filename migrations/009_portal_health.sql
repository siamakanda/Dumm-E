-- Portal API contract health (read-only canary + fail-safe gate).
CREATE TABLE IF NOT EXISTS portal_health (
  check_name            TEXT PRIMARY KEY,
  status                TEXT NOT NULL,
  kind                  TEXT,
  method                TEXT,
  endpoint              TEXT,
  detail                TEXT,
  http_status           INTEGER,
  required              INTEGER NOT NULL DEFAULT 1,
  consecutive_failures  INTEGER NOT NULL DEFAULT 0,
  first_failure_at      TEXT,
  last_failure_at       TEXT,
  last_success_at       TEXT,
  last_checked_at       TEXT NOT NULL
);
