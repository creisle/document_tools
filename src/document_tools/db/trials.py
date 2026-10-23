"""PostgreSQL persistence for ClinicalTrials.gov documents."""

from ..clients.clinical_trials import (
    batch_upsert_trial_documents,
    check_trial_documents_exist,
    connect,
    create_db_table,
    get_trial_documents_from_db,
    load_trials_to_db,
    replace_trial_terms,
    search_trials,
)

__all__ = [
    "batch_upsert_trial_documents",
    "check_trial_documents_exist",
    "connect",
    "create_db_table",
    "get_trial_documents_from_db",
    "search_trials",
    "load_trials_to_db",
    "replace_trial_terms",
]
