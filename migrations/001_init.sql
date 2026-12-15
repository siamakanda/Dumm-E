-- Dashboard store (DASHBOARD_PLAN / PROJECT_PLAN adapted to the flat repo).
-- Shares data/dumm_e.db with assignments.py, which keeps its own PRAGMA user_version.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS carriers (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  switch_carrier_id    TEXT UNIQUE,
  name                 TEXT NOT NULL,
  default_billing_cycle TEXT,
  date_format          TEXT,
  notes                TEXT
);

CREATE TABLE IF NOT EXISTS carrier_domains (
  carrier_id INTEGER NOT NULL REFERENCES carriers(id) ON DELETE CASCADE,
  domain     TEXT NOT NULL,
  PRIMARY KEY (carrier_id, domain)
);

CREATE TABLE IF NOT EXISTS trunks (
  id                    INTEGER PRIMARY KEY,   -- switch trunk id (authoritative)
  carrier_id            INTEGER REFERENCES carriers(id),
  name                  TEXT NOT NULL,
  default_billing_cycle TEXT,
  active_deck_id        INTEGER,
  synced_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  status                 TEXT NOT NULL,
  source                 TEXT NOT NULL DEFAULT 'upload',
  carrier_id             INTEGER REFERENCES carriers(id),
  trunk_id               INTEGER REFERENCES trunks(id),
  deck_type              TEXT,
  billing_cycle          TEXT,
  billing_cycle_confirmed INTEGER NOT NULL DEFAULT 0,
  effective_date         TEXT,
  extracted_json         TEXT,
  requested_deck_name    TEXT,
  switch_deck_id         INTEGER,
  previous_deck_id       INTEGER,
  converted_row_count    INTEGER,
  approved_by            TEXT,
  approved_at            TEXT,
  ai_used                INTEGER NOT NULL DEFAULT 0,
  failure_reason         TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);

CREATE TABLE IF NOT EXISTS job_files (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  role          TEXT NOT NULL,                 -- original | converted | email
  original_name TEXT,
  path          TEXT NOT NULL,
  sha256        TEXT NOT NULL,
  size_bytes    INTEGER NOT NULL,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_files_sha ON job_files(sha256);
CREATE INDEX IF NOT EXISTS idx_job_files_job ON job_files(job_id);

CREATE TABLE IF NOT EXISTS job_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id      INTEGER REFERENCES jobs(id),
  ts          TEXT NOT NULL,
  from_status TEXT,
  to_status   TEXT,
  action      TEXT NOT NULL,
  actor       TEXT NOT NULL,
  details_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, id);

CREATE TABLE IF NOT EXISTS commands (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  kind         TEXT NOT NULL,
  job_id       INTEGER REFERENCES jobs(id),
  payload_json TEXT,
  status       TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
  requested_by TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  started_at   TEXT,
  finished_at  TEXT,
  result_json  TEXT
);
CREATE INDEX IF NOT EXISTS idx_commands_pending ON commands(status, id);

CREATE TABLE IF NOT EXISTS job_diff_summary (
  job_id                 INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
  active_deck_id         INTEGER,
  counts_json            TEXT NOT NULL,
  avg_change_pct_json    TEXT,
  billing_terms_changed  INTEGER NOT NULL DEFAULT 0,
  computed_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_diff_rows (
  job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  prefix       TEXT NOT NULL,
  change       TEXT NOT NULL,
  old_inter    TEXT, new_inter TEXT,
  old_intra    TEXT, new_intra TEXT,
  old_indet    TEXT, new_indet TEXT,
  pct_inter    TEXT,
  PRIMARY KEY (job_id, prefix)
);
CREATE INDEX IF NOT EXISTS idx_diff_job_change ON job_diff_rows(job_id, change);

CREATE TABLE IF NOT EXISTS job_validation_findings (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id          INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  file_id         INTEGER REFERENCES job_files(id),
  severity        TEXT NOT NULL,               -- error | warning
  code            TEXT NOT NULL,
  message         TEXT NOT NULL,
  row_refs_json   TEXT,
  acknowledged_by TEXT,
  acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_findings_job ON job_validation_findings(job_id);
