-- Dashboard-managed email recipients (SMTP transport stays in .env).
CREATE TABLE IF NOT EXISTS email_recipients (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  email      TEXT NOT NULL COLLATE NOCASE,
  name       TEXT,
  active     INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_recipients_email
  ON email_recipients(email COLLATE NOCASE);
