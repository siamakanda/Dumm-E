-- Workflow revision: activation plan chosen at approval and stage-aware failures.
ALTER TABLE jobs ADD COLUMN planned_run_at TEXT;
ALTER TABLE jobs ADD COLUMN activation_mode TEXT;
ALTER TABLE jobs ADD COLUMN activation_replace INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN failure_stage TEXT;
