from pathlib import Path


def test_migration_and_runtime_schema_agree():
    root = Path(__file__).resolve().parents[2]
    migration = (root / "migrations" / "0007_add_trial_term_fallback.sql").read_text()
    runtime = (root / "src" / "document_tools" / "clients" / "clinical_trials.py").read_text()
    for field in (
        "linked_from_nct_id",
        "linked_from_version",
        "direction",
        "created_at",
        "reported_conditions_copied",
        "derived_conditions_copied",
        "reported_drugs_copied",
        "derived_drugs_copied",
        "terms_copied",
    ):
        assert field in migration and field in runtime
    assert "ON DELETE CASCADE" in migration


def test_allow_empty_trial_term_fallback_migration():
    root = Path(__file__).resolve().parents[2]
    migration = (root / "migrations/0008_allow_empty_trial_term_fallback.sql").read_text()
    assert "terms_copied >= 0" in migration
    assert "terms_copied > 0" not in migration
