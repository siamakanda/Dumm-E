-- D6: job-level column mapping, learned header profiles and scoped trunk aliases.
ALTER TABLE jobs ADD COLUMN column_map_json TEXT;
ALTER TABLE jobs ADD COLUMN transforms_json TEXT;

CREATE TABLE IF NOT EXISTS trunk_alias (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  alias         TEXT NOT NULL,
  carrier_id    INTEGER REFERENCES carriers(id),
  sender_domain TEXT,
  trunk_id      INTEGER NOT NULL REFERENCES trunks(id),
  confirmed_by  TEXT NOT NULL,
  confirmed_at  TEXT NOT NULL,
  source_job_id INTEGER REFERENCES jobs(id),
  active        INTEGER NOT NULL DEFAULT 1,
  CHECK (carrier_id IS NOT NULL OR sender_domain IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS header_profile (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  carrier_id        INTEGER NOT NULL REFERENCES carriers(id),
  fingerprint       TEXT NOT NULL,
  column_map_json   TEXT NOT NULL,
  transforms_json   TEXT,
  confirmed_by      TEXT NOT NULL,
  confirmed_at      TEXT NOT NULL,
  source_job_id     INTEGER REFERENCES jobs(id),
  active            INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_header_profile_active
  ON header_profile(carrier_id, fingerprint) WHERE active = 1;
CREATE INDEX IF NOT EXISTS idx_header_profile_lookup
  ON header_profile(carrier_id, fingerprint, active);
CREATE INDEX IF NOT EXISTS idx_trunk_alias_lookup
  ON trunk_alias(alias, active);
