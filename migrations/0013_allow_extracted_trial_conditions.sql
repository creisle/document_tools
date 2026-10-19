-- Introduce a distinct source for eligibility-text extraction.
-- Run after 0012 has completed; the migration does not alter normalizations.
-- Add/validate the new constraint before removing the old one to minimize
-- the time spent holding an ACCESS EXCLUSIVE lock on trial_condition.
ALTER TABLE trial_condition
    ADD CONSTRAINT trial_condition_extracted_source_check
    CHECK (source IN ('reported', 'derived', 'extracted')) NOT VALID;

ALTER TABLE trial_condition
    VALIDATE CONSTRAINT trial_condition_extracted_source_check;

BEGIN;
ALTER TABLE trial_condition DROP CONSTRAINT trial_condition_source_check;
ALTER TABLE trial_condition RENAME CONSTRAINT
    trial_condition_extracted_source_check TO trial_condition_source_check;
COMMIT;
