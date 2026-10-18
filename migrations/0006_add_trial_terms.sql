-- Run after creating the versioned trial_document table.
CREATE TABLE IF NOT EXISTS trial_condition (
    nct_id TEXT NOT NULL,
    trial_version DATE NOT NULL,
    name TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('reported', 'derived')),
    mesh_id TEXT,
    PRIMARY KEY (nct_id, trial_version, source, name),
    FOREIGN KEY (nct_id, trial_version)
        REFERENCES trial_document (nct_id, trial_version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trial_condition_name ON trial_condition(name);
CREATE INDEX IF NOT EXISTS idx_trial_condition_mesh_id ON trial_condition(mesh_id);
CREATE TABLE IF NOT EXISTS trial_drug (
    nct_id TEXT NOT NULL,
    trial_version DATE NOT NULL,
    name TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('reported', 'derived')),
    mesh_id TEXT,
    PRIMARY KEY (nct_id, trial_version, source, name),
    FOREIGN KEY (nct_id, trial_version)
        REFERENCES trial_document (nct_id, trial_version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trial_drug_name ON trial_drug(name);
CREATE INDEX IF NOT EXISTS idx_trial_drug_mesh_id ON trial_drug(mesh_id);
