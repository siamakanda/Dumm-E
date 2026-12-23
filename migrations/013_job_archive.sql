-- Local archive flag: hide completed/rolled-back tasks from the default dashboard list.
ALTER TABLE jobs ADD COLUMN archived_at TEXT;
