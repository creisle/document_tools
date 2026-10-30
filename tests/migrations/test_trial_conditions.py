from pathlib import Path


def test_schema_and_migration():
    root = Path(__file__).resolve().parents[2]
    sql = (root / "migrations" / "0009_add_trial_condition_normalization.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS trial_condition_normalization" in sql
    assert "PRIMARY KEY (nct_id, trial_version, condition_name, ontology, term_id)" in sql
    assert "ontology, term_id, trial_version, nct_id" in sql
    assert "condition_source" not in sql
    assert "condition_mesh_id" not in sql
    assert "ontology_source" not in sql
    assert (root / "migrations" / "0010_index_trial_condition_normalization_name.sql").exists()
    assert (root / "migrations" / "0011_index_trial_condition_lookup_names.sql").exists()
    migration = (
        root / "migrations" / "0012_unversion_trial_condition_normalization.sql"
    ).read_text()
    assert "RENAME TO trial_condition_normalization_versioned" in migration
    assert "PRIMARY KEY (condition_name, ontology, term_id)" in migration
    assert "DISTINCT ON (condition_name, ontology, term_id)" in migration
    assert "mapped_at DESC, trial_version DESC, nct_id DESC" in migration
    assert "DROP TABLE trial_condition_normalization_versioned;" in migration
    assert (root / "migrations" / "0012_unversion_trial_condition_normalization.down.sql").exists()
    code = (root / "src" / "document_tools" / "clients" / "clinical_trials.py").read_text()
    table = code.split("CREATE TABLE IF NOT EXISTS {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME}", 1)[
        1
    ].split("CREATE TABLE IF NOT EXISTS trial_term_fallback", 1)[0]
    assert "PRIMARY KEY (condition_name, ontology, term_id)" in table
    assert "trial_version" not in table
    assert "ontology_source" not in table
    assert "condition_source" not in table
    assert "condition_mesh_id" not in table


def test_migration_has_separate_condition_only_constraint():
    root = Path(__file__).resolve().parents[2]
    migration = (root / "migrations/0013_allow_extracted_trial_conditions.sql").read_text()
    assert "trial_condition_extracted_source_check" in migration
    assert "'reported', 'derived', 'extracted'" in migration
    assert "trial_drug" not in migration
