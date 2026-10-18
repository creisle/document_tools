-- Restores the versioned schema. Mappings written after migration will be lost.
-- Only works while the legacy table has NOT been dropped.
BEGIN;
DROP TABLE trial_condition_normalization;
ALTER TABLE trial_condition_normalization_versioned
    RENAME TO trial_condition_normalization;
ALTER TABLE trial_condition_normalization
    RENAME CONSTRAINT trial_condition_normalization_versioned_pkey
    TO trial_condition_normalization_pkey;
COMMIT;
