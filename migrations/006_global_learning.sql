-- Global learned column aliases across all trunks/carriers (transforms stay carrier-scoped),
-- plus provenance for an effective date prefilled from the rate-deck filename.
ALTER TABLE jobs ADD COLUMN effective_date_source TEXT;

CREATE TABLE IF NOT EXISTS global_column_alias (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  source_norm       TEXT NOT NULL,
  source_header     TEXT,
  target            TEXT NOT NULL,
  confirmed_by      TEXT NOT NULL,
  confirmed_at      TEXT NOT NULL,
  source_job_id     INTEGER REFERENCES jobs(id),
  source_carrier_id INTEGER REFERENCES carriers(id),
  active            INTEGER NOT NULL DEFAULT 1,
  reviewed_at       TEXT,
  reviewed_by       TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_global_column_alias_active
  ON global_column_alias(source_norm) WHERE active = 1;
CREATE INDEX IF NOT EXISTS idx_global_column_alias_lookup
  ON global_column_alias(target, active);

-- Backfill global aliases from any already-saved active carrier profiles (newest wins).
INSERT OR IGNORE INTO global_column_alias
  (source_norm, source_header, target, confirmed_by, confirmed_at,
   source_job_id, source_carrier_id, active)
SELECT
  replace(replace(replace(
    lower(trim(replace(CAST(je.value AS TEXT), '_', ' '))),
    char(9), ' '), char(10), ' '), char(13), ' ') AS source_norm,
  CAST(je.value AS TEXT),
  CAST(je.key AS TEXT),
  p.confirmed_by,
  p.confirmed_at,
  p.source_job_id,
  p.carrier_id,
  p.active
FROM header_profile p, json_each(COALESCE(p.column_map_json, '{}')) je
WHERE p.active = 1
  AND je.value IS NOT NULL
  AND trim(CAST(je.value AS TEXT)) <> ''
  AND CAST(je.key AS TEXT) IN (
    'prefix', 'destination', 'inter_rate', 'intra_rate', 'indeterminate_rate',
    'connect_fee', 'init_duration', 'increment', 'grace_time', 'effective_date')
ORDER BY p.id DESC;
