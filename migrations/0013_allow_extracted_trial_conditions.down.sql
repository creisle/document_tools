-- Refuse rollback while extracted conditions remain to avoid data loss.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trial_condition WHERE source = 'extracted' LIMIT 1) THEN
        RAISE EXCEPTION 'Delete or migrate extracted conditions before reverting 0013';
    END IF;
END $$;

ALTER TABLE trial_condition
    ADD CONSTRAINT trial_condition_legacy_source_check
    CHECK (source IN ('reported', 'derived')) NOT VALID;
ALTER TABLE trial_condition VALIDATE CONSTRAINT trial_condition_legacy_source_check;
BEGIN;
ALTER TABLE trial_condition DROP CONSTRAINT trial_condition_source_check;
ALTER TABLE trial_condition RENAME CONSTRAINT
    trial_condition_legacy_source_check TO trial_condition_source_check;
COMMIT;
