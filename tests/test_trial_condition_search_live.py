"""Fast, read-only PostgreSQL integration tests for trial condition search.

The test case is fixed: no full-table scans to discover candidate conditions.
Only the latest version of the named trial is read via its indexed NCT ID.
Mocked/database-free tests cover the unrestricted latest-version selection;
these tests exercise the actual PostgreSQL condition lookups.

Run with ``pytest tests/test_trial_condition_search_live.py -q``.
No network requests or database writes are made.
"""

from __future__ import annotations

from datetime import date

import pytest

from document_tools.clients import clinical_trials as ct

# Stable, explicit test case; do not select arbitrary rows from the live tables.
# This trial lists recurrent Ewing sarcoma among its reported conditions.
TEST_NCT_ID = "NCT05071209"
RAW_CONDITION = "Recurrent Ewing Sarcoma"
NORMALIZED_CONDITION = "Ewing Sarcoma"


@pytest.fixture(scope="module")
def live_db():
    """Skip only when a configured PostgreSQL database cannot be reached."""
    conn = None
    try:
        conn = ct.connect(read_only=True)
        conn.execute("SELECT 1")
    except Exception as exc:
        if conn is not None:
            conn.close()
        pytest.skip(f"live PostgreSQL database unavailable: {exc}")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="module")
def fixed_trial(live_db):
    """Read metadata for one hard-coded NCT ID using the primary-key index."""
    row = live_db.execute(
        """
        SELECT nct_id, trial_version, overall_status, intervention_type, age, sex
        FROM trial_document
        WHERE nct_id = %s
        ORDER BY trial_version DESC
        LIMIT 1
        """,
        [TEST_NCT_ID],
    ).fetchone()
    if row is None:
        pytest.skip(f"fixed test case {TEST_NCT_ID} is not stored in this database")
    return dict(row)


@pytest.fixture
def one_trial(monkeypatch, fixed_trial):
    """Bound the expensive all-trials selection to the fixed integration case.

    The actual PostgreSQL term searches still run.
    Global version selection is covered separately by the database-free tests.
    """
    monkeypatch.setattr(ct, "_selected_trial_versions", lambda conn, cutoff: [fixed_trial])
    return fixed_trial


def _assert_search_returns_fixed_trial(results, trial):
    matching = results.loc[results["nct_id"] == TEST_NCT_ID]
    assert len(matching) == 1
    version = matching.iloc[0]["trial_version"]
    if isinstance(version, date):
        version = version.isoformat()
    assert str(version) == str(trial["trial_version"])
    assert all(
        field in matching.columns for field in ("overall_status", "intervention_type", "age", "sex")
    )
    assert "text" not in matching and "json_data" not in matching


def test_live_postgres_search_by_raw_condition_name(live_db, one_trial):
    # Verify the hard-coded raw fixture, rather than dynamically choosing a term.
    assert live_db.execute(
        """
        SELECT 1 FROM trial_condition
        WHERE nct_id = %s AND trial_version = %s
          AND LOWER(name) = LOWER(%s)
        LIMIT 1
        """,
        [TEST_NCT_ID, one_trial["trial_version"], RAW_CONDITION],
    ).fetchone(), f"{TEST_NCT_ID} no longer has raw condition {RAW_CONDITION!r}"

    result = ct.search_trials([RAW_CONDITION], db_conn=live_db, sync=False)
    _assert_search_returns_fixed_trial(result, one_trial)


def test_live_postgres_search_by_normalized_condition_name(live_db, one_trial):
    # Ensure the case actually exercises the mapped-name table, not a raw hit.
    assert live_db.execute(
        """
        SELECT 1 FROM trial_condition AS c
        JOIN trial_condition_normalization AS m ON m.condition_name = c.name
        WHERE c.nct_id = %s AND c.trial_version = %s
          AND LOWER(m.term_name) = LOWER(%s)
        LIMIT 1
        """,
        [TEST_NCT_ID, one_trial["trial_version"], NORMALIZED_CONDITION],
    ).fetchone(), (
        f"{TEST_NCT_ID} has no normalization to {NORMALIZED_CONDITION!r}; "
        "update this fixed fixture if the ontology mapper's labels changed"
    )
    assert not live_db.execute(
        """
        SELECT 1 FROM trial_condition
        WHERE nct_id = %s AND trial_version = %s
          AND LOWER(name) = LOWER(%s)
        LIMIT 1
        """,
        [TEST_NCT_ID, one_trial["trial_version"], NORMALIZED_CONDITION],
    ).fetchone(), "normalized test label is also a raw condition"

    result = ct.search_trials([NORMALIZED_CONDITION], db_conn=live_db, sync=False)
    _assert_search_returns_fixed_trial(result, one_trial)


def test_live_postgres_search_status_and_intervention_filters(live_db, one_trial):
    # Use metadata on the fixed trial rather than scanning the database for a
    # case with the desired status or intervention type.
    assert one_trial["overall_status"]
    assert (one_trial["intervention_type"] or "").strip()

    result = ct.search_trials(
        [RAW_CONDITION],
        db_conn=live_db,
        status=one_trial["overall_status"].lower(),
        require_intervention=True,
        sync=False,
    )
    _assert_search_returns_fixed_trial(result, one_trial)
