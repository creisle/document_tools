-- Store condition-to-ontology mappings once per original condition name.
-- Keep the old 28M-row table for verification / explicit later cleanup.
-- Run this migration once, during a pause in trial ingestion.
BEGIN;

ALTER TABLE trial_condition_normalization
    RENAME TO trial_condition_normalization_versioned;
-- PostgreSQL retains the old primary-key index name after table rename.
ALTER TABLE trial_condition_normalization_versioned
    RENAME CONSTRAINT trial_condition_normalization_pkey
    TO trial_condition_normalization_versioned_pkey;

CREATE TABLE trial_condition_normalization (
    condition_name TEXT NOT NULL,
    ontology TEXT NOT NULL CHECK (ontology <> ''),
    term_id TEXT NOT NULL CHECK (term_id <> ''),
    term_name TEXT,
    score DOUBLE PRECISION,
    mapper_version TEXT,
    mapped_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (condition_name, ontology, term_id)
);

-- The same mapping was often copied to thousands of trial versions.
-- Retain all distinct (condition name, ontology, term ID) identities, taking
-- the most recently mapped metadata if copies disagree. Source version is
-- used only as a deterministic tiebreaker, not stored in the new table.
INSERT INTO trial_condition_normalization (
    condition_name, ontology, term_id, term_name, score, mapper_version, mapped_at
)
SELECT DISTINCT ON (condition_name, ontology, term_id)
    condition_name, ontology, term_id, term_name, score, mapper_version, mapped_at
FROM trial_condition_normalization_versioned
ORDER BY condition_name, ontology, term_id,
         mapped_at DESC, trial_version DESC, nct_id DESC;

CREATE INDEX idx_trial_condition_norm_global_term_name_lower
    ON trial_condition_normalization (LOWER(term_name));
CREATE INDEX idx_trial_condition_norm_global_concept
    ON trial_condition_normalization (ontology, term_id);

COMMIT;

-- The legacy table is deliberately retained. After verifying counts and
-- searches, reclaim storage explicitly (irreversible without a backup):
-- DROP TABLE trial_condition_normalization_versioned;
