from datetime import date

import pytest

from document_tools.clients.clinical_trials import connect, get_trials

TRIALS_WITH_HISTORY = ["NCT04576091", "NCT01748825"]

HISTORICAL_CUTOFFS = {"NCT04576091": "2021-01-23", "NCT01748825": "2013-11-15"}


@pytest.fixture(scope="module")
def db_conn():
    conn = connect()
    conn.execute("BEGIN")
    try:
        # Mark the fixed trials as recently checked so get_trials() exercises the
        # stored-latest path without making live ClinicalTrials.gov requests.
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO trial_lookup (nct_id, last_checked_at)
                VALUES (%s, CURRENT_TIMESTAMP)
                ON CONFLICT (nct_id) DO UPDATE
                SET last_checked_at = CURRENT_TIMESTAMP
                """,
                [(nct_id,) for nct_id in TRIALS_WITH_HISTORY],
            )
        yield conn
    finally:
        conn.execute("ROLLBACK")
        conn.close()


@pytest.mark.parametrize("nct_id", TRIALS_WITH_HISTORY)
def test_known_trials_have_multiple_distinct_historical_documents(db_conn, nct_id):
    rows = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
        ORDER BY trial_version
        """,
        (nct_id,),
    ).fetchall()

    assert len(rows) >= 2, f"expected multiple historical versions for {nct_id}"
    assert len({row["text"] for row in rows}) >= 2, (
        f"expected the rendered historical document to change for {nct_id}"
    )


def test_nct04576091_changes_across_january_2021_versions(db_conn):
    rows = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
          AND trial_version BETWEEN %s AND %s
        ORDER BY trial_version
        """,
        ("NCT04576091", date(2021, 1, 1), date(2021, 1, 31)),
    ).fetchall()

    assert len(rows) >= 2
    assert len({row["text"] for row in rows}) >= 2


def test_nct04576091_cutoff_date_returns_january_2021_historical_document(db_conn):
    expected = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
          AND trial_version <= %s
        ORDER BY trial_version DESC
        LIMIT 1
        """,
        ("NCT04576091", date(2021, 1, 23)),
    ).fetchone()

    assert expected is not None

    result = get_trials(["NCT04576091"], db_conn=db_conn, cutoff_date="2021-01-23")

    assert len(result) == 1
    row = result.iloc[0]
    assert row["trial_version"] == expected["trial_version"]
    assert row["text"] == expected["text"]
    assert row["overall_status"] == expected["overall_status"]


def test_nct01748825_has_historical_status_or_document_changes(db_conn):
    rows = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
        ORDER BY trial_version
        """,
        ("NCT01748825",),
    ).fetchall()

    assert len(rows) >= 2
    text_changed = len({row["text"] for row in rows}) >= 2
    status_changed = len({row["overall_status"] for row in rows}) >= 2
    assert text_changed or status_changed


@pytest.mark.parametrize("nct_id", TRIALS_WITH_HISTORY)
def test_get_trials_without_cutoff_returns_latest_stored_version(db_conn, nct_id):
    expected = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
        ORDER BY trial_version DESC
        LIMIT 1
        """,
        (nct_id,),
    ).fetchone()

    assert expected is not None

    result = get_trials([nct_id], db_conn=db_conn)

    assert len(result) == 1
    row = result.iloc[0]
    assert row["trial_version"] == expected["trial_version"]
    assert row["text"] == expected["text"]
    assert row["overall_status"] == expected["overall_status"]


@pytest.mark.parametrize("nct_id,cutoff_date", HISTORICAL_CUTOFFS.items())
def test_get_trials_with_cutoff_returns_expected_historical_version(db_conn, nct_id, cutoff_date):
    expected = db_conn.execute(
        """
        SELECT trial_version, text, overall_status
        FROM trial_document
        WHERE nct_id = %s
          AND trial_version <= %s
        ORDER BY trial_version DESC
        LIMIT 1
        """,
        (nct_id, cutoff_date),
    ).fetchone()

    assert expected is not None, f"expected historical data for {nct_id} by {cutoff_date}"

    result = get_trials([nct_id], db_conn=db_conn, cutoff_date=cutoff_date)

    assert len(result) == 1
    row = result.iloc[0]
    assert row["trial_version"] == expected["trial_version"]
    assert row["text"] == expected["text"]
    assert row["overall_status"] == expected["overall_status"]
