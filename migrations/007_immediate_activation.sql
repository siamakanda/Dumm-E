-- Optional immediate "publish + activate" from the Review page (effective_date rows blanked
-- on upload; the job's effective date is still kept for the deck name).
ALTER TABLE jobs ADD COLUMN activate_now INTEGER NOT NULL DEFAULT 0;
