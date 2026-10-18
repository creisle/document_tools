-- Record provenance for inferred condition/drug terms by target trial version.
-- Run after 0006_add_trial_terms.sql.
CREATE TABLE IF NOT EXISTS trial_term_fallback (
    nct_id TEXT NOT NULL,
    trial_version DATE NOT NULL,
    linked_from_nct_id TEXT NOT NULL,
    linked_from_version DATE NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('previous', 'next')),
    reported_conditions_copied INTEGER NOT NULL DEFAULT 0,
    derived_conditions_copied INTEGER NOT NULL DEFAULT 0,
    reported_drugs_copied INTEGER NOT NULL DEFAULT 0,
    derived_drugs_copied INTEGER NOT NULL DEFAULT 0,
    terms_copied INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (nct_id, trial_version),
    FOREIGN KEY (nct_id, trial_version)
        REFERENCES trial_document (nct_id, trial_version) ON DELETE CASCADE,
    CHECK (linked_from_nct_id = nct_id),
    CHECK (linked_from_version <> trial_version),
    CHECK (reported_conditions_copied >= 0 AND derived_conditions_copied >= 0
           AND reported_drugs_copied >= 0 AND derived_drugs_copied >= 0),
    CHECK (terms_copied > 0 AND terms_copied =
           reported_conditions_copied + derived_conditions_copied
           + reported_drugs_copied + derived_drugs_copied)
);
CREATE INDEX IF NOT EXISTS idx_trial_term_fallback_donor
    ON trial_term_fallback(linked_from_nct_id, linked_from_version);
