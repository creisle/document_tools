-- Zero-term donors are legitimate: keep their provenance instead of searching
-- past them or repeatedly attempting to backfill the same target version.
-- Run after 0007_add_trial_term_fallback.sql.
DO $$
DECLARE old_constraint TEXT;
BEGIN
    FOR old_constraint IN
        SELECT con.conname
        FROM pg_constraint AS con
        WHERE con.conrelid = 'trial_term_fallback'::regclass
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) ~ 'terms_copied[[:space:]]*>[[:space:]]*0'
    LOOP
        EXECUTE format('ALTER TABLE trial_term_fallback DROP CONSTRAINT %I', old_constraint);
    END LOOP;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint AS con
        WHERE con.conrelid = 'trial_term_fallback'::regclass
          AND con.conname = 'trial_term_fallback_copy_counts_nonnegative'
    ) THEN
        ALTER TABLE trial_term_fallback
            ADD CONSTRAINT trial_term_fallback_copy_counts_nonnegative CHECK (
                terms_copied >= 0 AND
                terms_copied = reported_conditions_copied + derived_conditions_copied
                             + reported_drugs_copied + derived_drugs_copied
            );
    END IF;
END $$;
