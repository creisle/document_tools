"""Search raw and mapped condition names in the version selected by the cutoff."""

import re
import sqlite3

import pandas as pd
import pytest

from document_tools.clients import clinical_trials as ct
from document_tools.db.trials import search_trials as db_search_trials


class SqlitePostgresAdapter:
    """Translate the limited psycopg ANY(array) query for SQLite-backed tests."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.calls = []
        self.db.executescript("""
            CREATE TABLE trial_document (
                nct_id TEXT NOT NULL,
                trial_version TEXT NOT NULL,
                text TEXT NOT NULL,
                overall_status TEXT,
                intervention_type TEXT,
                age TEXT,
                sex TEXT,
                PRIMARY KEY (nct_id, trial_version)
            );
            CREATE TABLE trial_condition (
                nct_id TEXT NOT NULL,
                trial_version TEXT NOT NULL,
                name TEXT NOT NULL
            );
            CREATE TABLE trial_condition_normalization (
                condition_name TEXT NOT NULL,
                term_name TEXT NOT NULL,
                PRIMARY KEY(condition_name, term_name)
            );
        """)

    def __del__(self):
        self.db.close()

    def add(
        self,
        nct_id,
        date,
        raw=(),
        mapped=(),
        status="RECRUITING",
        intervention="DRUG",
        age=None,
        sex=None,
    ):
        self.db.execute(
            "INSERT INTO trial_document VALUES (?, ?, ?, ?, ?, ?, ?)",
            (nct_id, date, f"text for {nct_id} {date}", status, intervention, age, sex),
        )
        self.db.executemany(
            "INSERT INTO trial_condition VALUES (?, ?, ?)", [(nct_id, date, name) for name in raw]
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO trial_condition_normalization VALUES (?, ?)",
            [(name, mapped_name) for name in raw for mapped_name in mapped],
        )

    def execute(self, query, params):
        self.calls.append((query, params))
        converted = []
        params = list(params)
        raw = query
        if "UNNEST(" in query:
            ids, versions, *remaining = params
            assert len(ids) == len(versions) and ids
            # SQLite lacks Postgres's multi-array UNNEST: build a small
            # read-only derived table for the test's selected version keys.
            rows = list(zip(ids, versions))
            expression = (
                "(SELECT ? AS nct_id, ? AS trial_version"
                + (" UNION ALL SELECT ?, ?" * (len(rows) - 1))
                + ") AS eligible"
            )
            raw = re.sub(
                r"UNNEST\(%s::text\[\], %s::date\[\]\) AS eligible\(nct_id, trial_version\)",
                expression,
                raw,
            )
            converted.extend(v for pair in rows for v in pair)
            params = remaining
        raw = re.sub(r"= ANY\(%s::text\[\]\)", "IN __ARRAY__", raw)
        values = iter(params)

        # Preserve ordering by walking all bind placeholders in the SQL.
        def replace(m):
            value = next(values)
            if m.group(0) == "__ARRAY__":
                converted.extend(value)
                return "(" + ", ".join("?" for _ in value) + ")"
            converted.append(value)
            return "?"

        sql = re.sub(r"__ARRAY__|%s", replace, raw)
        assert list(values) == []
        return self.db.execute(sql, converted)


def populate(conn):
    # An old match is not enough when the latest trial version no longer matches.
    conn.add("NCT00000001", "2026-01-01", raw=["Breast Cancer"])
    conn.add("NCT00000001", "2026-03-01", raw=["Melanoma"], status="COMPLETED")
    # The latest mapping can match even though the original condition does not.
    conn.add(
        "NCT00000002",
        "2026-02-01",
        raw=["Breast Tumor"],
        mapped=["Breast Cancer"],
        status="COMPLETED",
    )
    # Multiple raw/mapped hits must return this version only once.
    conn.add("NCT00000003", "2026-02-01", raw=["breast CANCER"], mapped=["Breast Cancer"])
    conn.add("NCT00000004", "2026-04-01", raw=["Glioma"], status="NOT_YET_RECRUITING")
    # This trial is too new at the earlier cutoff.
    conn.add("NCT00000005", "2026-05-01", raw=["Breast Cancer"])


def test_latest_version_matches_either_original_or_normalized_name():
    conn = SqlitePostgresAdapter()
    populate(conn)
    result = ct.search_trials(
        conditions={"BREAST cancer", "breast cancer"}, db_conn=conn, sync=False
    )
    assert result["nct_id"].tolist() == ["NCT00000002", "NCT00000003", "NCT00000005"]
    assert len(conn.calls) == 3
    assert "MAX(trial_version)" in conn.calls[0][0]
    assert "trial_condition_normalization" in conn.calls[1][0]
    assert "SELECT DISTINCT condition_name" in conn.calls[1][0]
    assert "trial_condition AS term" in conn.calls[2][0]
    assert list(result.columns) == [
        "nct_id",
        "trial_version",
        "overall_status",
        "intervention_type",
        "age",
        "sex",
    ]
    assert "text" not in result and "json_data" not in result


def test_global_mapping_is_reused_across_trial_versions():
    conn = SqlitePostgresAdapter()
    conn.add("NCT00000007", "2026-02-01", raw=["Breast Tumor"], mapped=["Breast Cancer"])
    conn.add("NCT00000008", "2026-03-01", raw=["Breast Tumor"])
    conn.add("NCT00000009", "2026-02-01", raw=["Breast Tumor"], mapped=["Breast Cancer"])
    conn.add("NCT00000009", "2026-04-01", raw=["Melanoma"])
    result = ct.search_trials(["Breast Cancer"], db_conn=conn, sync=False)
    assert result["nct_id"].tolist() == ["NCT00000007", "NCT00000008"]


def test_cutoff_applies_to_version_selection_before_matching():
    conn = SqlitePostgresAdapter()
    populate(conn)
    result = ct.search_trials(["  Breast Cancer  "], conn, "2026-02-15", sync=False)
    assert result["nct_id"].tolist() == ["NCT00000001", "NCT00000002", "NCT00000003"]
    assert result.set_index("nct_id").loc["NCT00000001", "trial_version"] == "2026-01-01"
    assert ct.search_trials(["Melanoma"], conn, "2026-02-15", sync=False).empty
    assert ct.search_trials(["Breast Cancer"], conn, "2025-12-31", sync=False).empty


def test_multiple_names_are_or_and_each_trial_returns_once():
    conn = SqlitePostgresAdapter()
    populate(conn)
    result = ct.search_trials(["Breast Cancer", "Glioma", "breast cancer"], conn, sync=False)
    assert result["nct_id"].tolist() == ["NCT00000002", "NCT00000003", "NCT00000004", "NCT00000005"]


def test_empty_names_do_not_touch_database():
    conn = SqlitePostgresAdapter()
    assert ct.search_trials(["  ", ""], conn, sync=False).empty
    assert conn.calls == []


def test_invalid_conditions_and_dates():
    conn = SqlitePostgresAdapter()
    with pytest.raises(TypeError, match="strings"):
        ct.search_trials(conditions=["Breast Cancer", 123], db_conn=conn, sync=False)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        ct.search_trials(["Breast Cancer"], conn, "2026/02/01", sync=False)


def test_auto_connection_is_read_only_and_closed(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    calls = []

    class Wrapper:
        def execute(self, query, params):
            return conn.execute(query, params)

        def close(self):
            calls.append("closed")

    def get_conn(*, read_only):
        calls.append(("read_only", read_only))
        return Wrapper()

    monkeypatch.setattr(ct, "connect", get_conn)
    assert len(ct.search_trials("Breast Cancer", sync=False)) == 3
    assert calls == [("read_only", True), "closed"]


def test_public_db_import_is_same_function():
    assert db_search_trials is ct.search_trials


def test_raw_name_match_without_external_db_or_network():
    conn = SqlitePostgresAdapter()
    conn.add(
        "NCT00000101",
        "2026-04-01",
        raw=["Distinctive Reported Condition"],
        mapped=["Unrelated Ontology Label"],
    )

    result = ct.search_trials(["distinctive reported condition"], db_conn=conn, sync=False)

    assert result[["nct_id", "trial_version"]].to_dict("records") == [
        {"nct_id": "NCT00000101", "trial_version": "2026-04-01"}
    ]


def test_normalized_name_match_without_external_db_or_network():
    conn = SqlitePostgresAdapter()
    conn.add(
        "NCT00000102",
        "2026-04-02",
        raw=["Different Original Condition"],
        mapped=["Standardized Ontology Condition"],
    )

    result = ct.search_trials(["STANDARDIZED ONTOLOGY CONDITION"], db_conn=conn, sync=False)

    assert result[["nct_id", "trial_version"]].to_dict("records") == [
        {"nct_id": "NCT00000102", "trial_version": "2026-04-02"}
    ]


def test_current_watermark_skips_sync_and_searches(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-18")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")
    monkeypatch.setattr(ct, "update_changed_trials_in_db", lambda: pytest.fail("already current"))
    result = ct.search_trials(["Breast Cancer"], db_conn=conn)
    assert len(result) == 3
    assert len(conn.calls) == 3


def test_stale_watermark_syncs_first_and_finds_new_trial(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    events = []
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")

    def synchronize():
        events.append("sync")
        conn.add("NCT00000006", "2026-10-18", raw=["Breast Cancer"])

    monkeypatch.setattr(ct, "update_changed_trials_in_db", synchronize)
    result = ct.search_trials(["Breast Cancer"], db_conn=conn)
    assert events == ["sync"]
    assert "NCT00000006" in result["nct_id"].tolist()
    assert len(conn.calls) == 3  # All search queries execute after sync.


def test_historical_cutoff_covered_by_watermark_skips_sync(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-09-01")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")
    monkeypatch.setattr(
        ct, "update_changed_trials_in_db", lambda: pytest.fail("historical date covered")
    )
    result = ct.search_trials(["Breast Cancer"], db_conn=conn, cutoff_date="2026-02-15")
    assert result["nct_id"].tolist() == ["NCT00000001", "NCT00000002", "NCT00000003"]


def test_historical_cutoff_after_watermark_triggers_sync(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-02-01")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")
    events = []
    monkeypatch.setattr(ct, "update_changed_trials_in_db", lambda: events.append("sync"))
    ct.search_trials(["Breast Cancer"], db_conn=conn, cutoff_date="2026-02-15")
    assert events == ["sync"]


def test_sync_failure_fails_closed_and_does_not_search(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")

    def failed_sync():
        raise OSError("ClinicalTrials.gov unavailable")

    monkeypatch.setattr(ct, "update_changed_trials_in_db", failed_sync)
    with pytest.raises(OSError, match="unavailable"):
        ct.search_trials(["Breast Cancer"], db_conn=conn)
    assert conn.calls == []


def test_auto_sync_uses_separate_writable_connection(monkeypatch):
    conn = SqlitePostgresAdapter()
    conn.add("NCT00000007", "2026-10-18", raw=["Lymphoma"])
    modes = []
    closed = []

    class ReadOnlyWrapper:
        def execute(self, query, params):
            return conn.execute(query, params)

        def close(self):
            closed.append(True)

    def open_conn(*, read_only):
        modes.append(read_only)
        return ReadOnlyWrapper()

    monkeypatch.setattr(ct, "connect", open_conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "_current_db_date", lambda _: "2026-10-18")
    syncs = []
    monkeypatch.setattr(ct, "update_changed_trials_in_db", lambda: syncs.append(True))
    assert len(ct.search_trials(["Lymphoma"])) == 1
    assert modes == [True]
    assert syncs == [True]
    assert closed == [True]


def test_uninitialized_sync_watermark_requires_explicit_db_only_lookup(monkeypatch):
    conn = SqlitePostgresAdapter()
    populate(conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: None)
    with pytest.raises(RuntimeError, match="watermark"):
        ct.search_trials(["Breast Cancer"], db_conn=conn)
    assert conn.calls == []
    assert not ct.search_trials(["Melanoma"], db_conn=conn, sync=False).empty


def test_search_trials_filters_status_on_selected_version():
    conn = SqlitePostgresAdapter()
    populate(conn)
    assert ct.search_trials(["Breast Cancer"], db_conn=conn, status="RECRUITING", sync=False)[
        "nct_id"
    ].tolist() == ["NCT00000003", "NCT00000005"]
    assert ct.search_trials(["Breast Cancer"], db_conn=conn, status=["completed"], sync=False)[
        "nct_id"
    ].tolist() == ["NCT00000002"]
    # The former status of a trial must not allow its current version to match.
    assert ct.search_trials(
        ["Breast Cancer"], db_conn=conn, status="COMPLETED", cutoff_date="2026-02-15", sync=False
    )["nct_id"].tolist() == ["NCT00000002"]


def test_search_trials_accepts_multiple_statuses_with_case_insensitive_matching():
    conn = SqlitePostgresAdapter()
    populate(conn)
    results = ct.search_trials(
        ["Breast Cancer", "Glioma"],
        db_conn=conn,
        status=[" recruiting ", "not_yet_recruiting"],
        sync=False,
    )
    assert results["nct_id"].tolist() == ["NCT00000003", "NCT00000004", "NCT00000005"]


def test_search_trials_invalid_status_input_and_empty_status_list():
    conn = SqlitePostgresAdapter()
    populate(conn)
    with pytest.raises(TypeError, match="status"):
        ct.search_trials(["Breast Cancer"], db_conn=conn, status=[123], sync=False)
    assert ct.search_trials(["Breast Cancer"], db_conn=conn, status=[], sync=False).empty
    with pytest.raises(TypeError, match="status"):
        ct.search_trials(["Breast Cancer"], db_conn=conn, status=42, sync=False)
    assert conn.calls == []


def test_search_trials_without_status_filter_returns_unchanged_results():
    conn = SqlitePostgresAdapter()
    populate(conn)
    assert ct.search_trials("Breast Cancer", db_conn=conn, sync=False)["nct_id"].tolist() == [
        "NCT00000002",
        "NCT00000003",
        "NCT00000005",
    ]


def test_status_filter_applies_to_historical_version_not_current_status():
    conn = SqlitePostgresAdapter()
    populate(conn)
    results = ct.search_trials(
        ["Breast Cancer"], db_conn=conn, cutoff_date="2026-02-15", status="recruiting", sync=False
    )
    assert results["nct_id"].tolist() == ["NCT00000001", "NCT00000003"]


def test_requires_intervention_type_only_on_selected_version():
    conn = SqlitePostgresAdapter()
    conn.add("NCT01", "2026-01-01", raw=["Breast Cancer"], intervention="DRUG")
    conn.add("NCT01", "2026-02-01", raw=["Breast Cancer"], intervention="")
    conn.add("NCT02", "2026-02-01", raw=["Breast Cancer"], intervention=None)
    conn.add("NCT03", "2026-02-01", raw=["Breast Cancer"], intervention="  ")
    conn.add("NCT04", "2026-02-01", raw=["Breast Cancer"], intervention=" BIOLOGICAL ")
    assert ct.search_trials(["Breast Cancer"], db_conn=conn, sync=False, require_intervention=True)[
        "nct_id"
    ].tolist() == ["NCT04"]
    assert ct.search_trials(
        ["Breast Cancer"],
        db_conn=conn,
        sync=False,
        require_intervention=True,
        cutoff_date="2026-01-31",
    )["nct_id"].tolist() == ["NCT01"]


def test_status_then_intervention_then_names_filtering():
    conn = SqlitePostgresAdapter()
    conn.add("NCT01", "2026-01-01", raw=["Breast Cancer"], status="COMPLETED", intervention="DRUG")
    conn.add("NCT02", "2026-01-01", raw=["Breast Cancer"], status="RECRUITING", intervention="")
    conn.add(
        "NCT03",
        "2026-01-01",
        raw=["Glioma"],
        mapped=["Breast Cancer"],
        status="RECRUITING",
        intervention="DRUG",
    )
    conn.add("NCT04", "2026-01-01", raw=["Breast Cancer"], status="RECRUITING", intervention="DRUG")
    result = ct.search_trials(
        ["Breast Cancer"],
        db_conn=conn,
        sync=False,
        status=["recruiting"],
        require_intervention=True,
    )
    assert result["nct_id"].tolist() == ["NCT03", "NCT04"]
    assert len(conn.calls) == 3
    # The label lookup is independent of trial versions; the raw trial-condition
    # lookup still receives only metadata-filtered candidate versions.
    assert conn.calls[1][1] == [["breast cancer"]]
    assert conn.calls[2][1][0] == ["NCT03", "NCT04"]


def test_empty_after_metadata_filters_does_not_search_conditions():
    conn = SqlitePostgresAdapter()
    conn.add("NCT01", "2026-01-01", raw=["Breast Cancer"], intervention="")
    assert ct.search_trials(
        ["Breast Cancer"], db_conn=conn, sync=False, require_intervention=True
    ).empty
    assert len(conn.calls) == 1


def test_invalid_require_intervention():
    conn = SqlitePostgresAdapter()
    with pytest.raises(TypeError, match="require_intervention"):
        ct.search_trials(["Breast Cancer"], db_conn=conn, sync=False, require_intervention="yes")
    assert conn.calls == []


def test_search_returns_metadata_for_client_side_filtering_without_full_document():
    conn = SqlitePostgresAdapter()
    conn.add(
        "NCT00000103",
        "2026-08-01",
        raw=["Melanoma"],
        status="RECRUITING",
        intervention="DRUG",
        age="ADULT",
        sex="ALL",
    )
    result = ct.search_trials("Melanoma", db_conn=conn, sync=False)
    assert result.to_dict("records") == [
        {
            "nct_id": "NCT00000103",
            "trial_version": "2026-08-01",
            "overall_status": "RECRUITING",
            "intervention_type": "DRUG",
            "age": "ADULT",
            "sex": "ALL",
        }
    ]
    assert all("SELECT trial.*" not in statement for statement, _ in conn.calls)
    assert len(conn.calls) == 3
