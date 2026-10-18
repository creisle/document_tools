-- Final version-specific condition ontology normalization schema.
-- Retains the original name and trial-version identifiers for direct lookup.
-- Raw reported/derived source and MeSH IDs remain in trial_condition.
BEGIN;

CREATE TABLE IF NOT EXISTS trial_condition_normalization (
    nct_id TEXT NOT NULL,
    trial_version DATE NOT NULL,
    condition_name TEXT NOT NULL,
    ontology TEXT NOT NULL CHECK (ontology <> ''),
    term_id TEXT NOT NULL CHECK (term_id <> ''),
    term_name TEXT,
    score DOUBLE PRECISION,
    mapper_version TEXT,
    mapped_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (nct_id, trial_version, condition_name, ontology, term_id),
    FOREIGN KEY (nct_id, trial_version)
        REFERENCES trial_document (nct_id, trial_version) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_concept_version
    ON trial_condition_normalization (ontology, term_id, trial_version, nct_id);

COMMIT;
