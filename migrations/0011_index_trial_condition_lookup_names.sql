-- Index exact, case-insensitive condition-name lookup in both term tables.
CREATE INDEX IF NOT EXISTS idx_trial_condition_name_lower
    ON trial_condition (LOWER(name));
CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_term_name_lower
    ON trial_condition_normalization (LOWER(term_name));
