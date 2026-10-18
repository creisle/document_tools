-- Roll back zero-term provenance support only when none remain.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trial_term_fallback WHERE terms_copied = 0) THEN
        RAISE EXCEPTION 'Cannot roll back migration 0008 with zero-term trial_term_fallback records';
    END IF;
    ALTER TABLE trial_term_fallback
        DROP CONSTRAINT trial_term_fallback_copy_counts_nonnegative;
    ALTER TABLE trial_term_fallback
        ADD CONSTRAINT trial_term_fallback_positive_counts CHECK (
            terms_copied > 0 AND
            terms_copied = reported_conditions_copied + derived_conditions_copied
                         + reported_drugs_copied + derived_drugs_copied
        );
END $$;
