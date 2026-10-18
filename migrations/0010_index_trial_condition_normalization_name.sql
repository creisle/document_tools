-- Speed up automatic reuse of known condition mappings during trial ingestion.
CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_condition_name
    ON trial_condition_normalization (condition_name);
