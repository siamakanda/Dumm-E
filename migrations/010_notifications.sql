-- Notification outbox: durable delivery, retries and dedupe state.
CREATE TABLE IF NOT EXISTS notifications (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  event           TEXT NOT NULL,
  level           TEXT,
  message         TEXT NOT NULL,
  job_id          INTEGER,
  details_json    TEXT,
  channel         TEXT NOT NULL,
  dedupe_key      TEXT,
  status          TEXT NOT NULL DEFAULT 'pending',   -- pending | sending | sent | failed
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  claimed_at      TEXT,
  last_error      TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  sent_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_due
  ON notifications(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_notifications_dedupe
  ON notifications(dedupe_key, created_at);
