-- Multi-user dashboard accounts: scrypt hashes, roles, enable/disable and per-user session epochs.
CREATE TABLE IF NOT EXISTS users (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  username            TEXT NOT NULL COLLATE NOCASE UNIQUE,
  display_name        TEXT,
  password_hash       TEXT NOT NULL,
  role                TEXT NOT NULL DEFAULT 'operator'
                      CHECK (role IN ('admin', 'operator')),
  active              INTEGER NOT NULL DEFAULT 1,
  session_epoch       INTEGER NOT NULL DEFAULT 1,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  last_login_at       TEXT,
  password_changed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username COLLATE NOCASE);
