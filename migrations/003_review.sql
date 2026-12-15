-- D8: explicit keep/review acknowledgement for learned rows after reject/rollback.
ALTER TABLE header_profile ADD COLUMN reviewed_at TEXT;
ALTER TABLE header_profile ADD COLUMN reviewed_by TEXT;
ALTER TABLE trunk_alias ADD COLUMN reviewed_at TEXT;
ALTER TABLE trunk_alias ADD COLUMN reviewed_by TEXT;
