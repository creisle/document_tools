-- Track condition names that were processed by the normalizer but had no match.
BEGIN;

CREATE TABLE IF NOT EXISTS trial_condition_normalization_attempt (
    condition_name TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('no_match')),
    mapper_version TEXT,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

COMMIT;
