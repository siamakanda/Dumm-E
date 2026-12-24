-- Assignment queue. Previously created and upgraded by assignments.py using PRAGMA user_version;
-- it now shares db.py's numbered migration ledger so one connection pass migrates the whole file.
CREATE TABLE IF NOT EXISTS assignments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER,
    deck_id          INTEGER NOT NULL,
    deck_name        TEXT,
    trunk_id         INTEGER NOT NULL,
    trunk_name       TEXT,
    run_at           TEXT NOT NULL,
    previous_deck_id INTEGER,
    previous_captured INTEGER NOT NULL DEFAULT 0,
    rolled_back_at   TEXT,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    next_attempt_at  TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(deck_id, trunk_id, run_at)
);
CREATE INDEX IF NOT EXISTS idx_assignments_due ON assignments(status, run_at);
CREATE INDEX IF NOT EXISTS idx_assignments_trunk ON assignments(status, trunk_id);

-- Older queue databases may lack columns added after their creation. db.py skips an ADD COLUMN
-- whose column already exists, so these are safe on fresh and partially upgraded files alike.
ALTER TABLE assignments ADD COLUMN next_attempt_at TEXT;
ALTER TABLE assignments ADD COLUMN previous_captured INTEGER NOT NULL DEFAULT 0;
ALTER TABLE assignments ADD COLUMN rolled_back_at TEXT;
ALTER TABLE assignments ADD COLUMN job_id INTEGER;

-- A row that already carries a previous_deck_id was captured by the old worker.
UPDATE assignments SET previous_captured=1
WHERE previous_deck_id IS NOT NULL AND previous_captured=0;
