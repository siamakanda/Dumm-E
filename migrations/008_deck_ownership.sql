-- Durable record of switch rate decks created by Dumm-E, independent of JSONL log rotation.
CREATE TABLE IF NOT EXISTS owned_decks (
  deck_id    INTEGER PRIMARY KEY,
  name       TEXT,
  job_id     INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
  source     TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_owned_decks_job ON owned_decks(job_id);
