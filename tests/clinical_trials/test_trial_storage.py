from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import document_tools.clients.clinical_trials as ct

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial(name: str = "clinicaltrials_NCT05919264.json") -> dict:
    return json.loads((DATA / name).read_text())


def test_connect_initializes_tables_only_for_writable_connection(monkeypatch):
    writable = object()
    readonly = object()
    calls = []

    def fake_connect(read_only=False, **kwargs):
        return readonly if read_only else writable

    monkeypatch.setattr(ct, "db_connect", fake_connect)
    monkeypatch.setattr(ct, "create_db_table", lambda conn: calls.append(conn))
    assert ct.connect() is writable
    assert ct.connect(read_only=True) is readonly
    assert calls == [writable]


def test_get_trials_needing_refresh_empty_and_negative_expiry():
    conn = object()
    assert ct._get_trials_needing_refresh(conn, []) == set()
    with pytest.raises(AssertionError, match="cannot be negative"):
        ct._get_trials_needing_refresh(conn, ["NCT05919264"], expiry_days=-1)


class QueryResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class RefreshConnection:
    def __init__(self, stored=(), lookups=(), stale=()):
        self.stored = stored
        self.lookups = lookups
        self.stale = stale
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if f"FROM {ct.TRIAL_ALIAS_TABLE_NAME}" in sql and "SELECT alias_nct_id" in sql:
            return QueryResult([])
        if "SELECT DISTINCT nct_id" in sql:
            return QueryResult([{"nct_id": value} for value in self.stored])
        if "last_checked_at <" in sql:
            return QueryResult([{"nct_id": value} for value in self.stale])
        if "SELECT nct_id, last_checked_at" in sql:
            return QueryResult(
                [{"nct_id": value, "last_checked_at": "2026-10-05"} for value in self.lookups]
            )
        raise AssertionError(sql)


def test_get_trials_needing_refresh_missing_lookup_and_stale_rows():
    conn = RefreshConnection(
        stored=("NCT05919264", "NCT05267626"),
        lookups=("NCT05919264", "NCT05267626"),
        stale=("NCT05267626",),
    )
    assert ct._get_trials_needing_refresh(
        conn, ["nct05919264", "nct05267626", "nct00000000"], expiry_days=7
    ) == {"NCT05267626", "NCT00000000"}


def test_check_trial_documents_exist_returns_only_fresh_trials():
    conn = RefreshConnection(stored=("NCT05919264", "NCT05267626"), lookups=("NCT05919264",))
    assert ct.check_trial_documents_exist(conn, ["nct05919264", "nct05267626"], expiry_days=7) == {
        "NCT05919264"
    }


class ExecuteRecorder:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return QueryResult([])


def test_clear_nonlatest_trial_json_noop_for_empty_ids():
    conn = ExecuteRecorder()
    ct.clear_nonlatest_trial_json(conn, [])
    assert conn.calls == []


def test_clear_nonlatest_trial_json_uppercases_and_deduplicates_ids():
    conn = ExecuteRecorder()
    ct.clear_nonlatest_trial_json(conn, ["nct05919264", "NCT05919264", "nct05267626"])
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "SET json_data = NULL" in sql
    assert params == ["NCT05267626", "NCT05919264"]


class CursorRecorder:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def executemany(self, sql, rows):
        self.calls.append((sql, rows))


class CursorConnection:
    def __init__(self):
        self.cursor_obj = CursorRecorder()

    def cursor(self):
        return self.cursor_obj


def test_mark_trials_checked_noop_for_empty_ids():
    conn = CursorConnection()
    ct._mark_trials_checked(conn, [])
    assert conn.cursor_obj.calls == []


def test_mark_trials_checked_uppercases_ids():
    conn = CursorConnection()
    ct._mark_trials_checked(conn, ["nct05919264", "NCT05267626"])
    assert len(conn.cursor_obj.calls) == 1
    _, rows = conn.cursor_obj.calls[0]
    assert rows == [("NCT05919264",), ("NCT05267626",)]


def _trial_row(trial: dict) -> dict:
    protocol = trial["protocolSection"]
    return {
        "nct_id": protocol["identificationModule"]["nctId"],
        "trial_version": ct._get_trial_version(trial),
        "text": ct.build_trial_document(trial),
        "overall_status": protocol["statusModule"]["overallStatus"],
        "json_data": trial,
        "intervention_type": ct.parse_intervention_types(trial),
        "age": ct.parse_trial_age(trial),
        "sex": ct.parse_trial_sex(trial),
    }


def test_batch_upsert_trial_documents_requires_all_columns():
    with pytest.raises(AssertionError, match="missing required column: trial_version"):
        ct.batch_upsert_trial_documents(object(), pd.DataFrame([{"nct_id": "NCT05919264"}]))


def test_batch_upsert_trial_documents_rejects_duplicate_versions():
    row = _trial_row(_trial())
    df = pd.DataFrame([row, row])
    with pytest.raises(AssertionError, match="should be unique"):
        ct.batch_upsert_trial_documents(object(), df)


def test_batch_upsert_trial_documents_prepares_real_trial_for_db(monkeypatch):
    captured = {}
    row = _trial_row(_trial())
    row["nct_id"] = row["nct_id"].lower()

    def fake_append(df, table, conn, **kwargs):
        captured["df"] = df
        captured["table"] = table
        captured["kwargs"] = kwargs

    monkeypatch.setattr(ct, "append_df_to_sql", fake_append)
    ct.batch_upsert_trial_documents(object(), pd.DataFrame([row]), no_progress_bar=True)
    inserted = captured["df"]
    assert inserted.iloc[0]["nct_id"] == "NCT05919264"
    assert inserted.iloc[0]["json_data"].obj == _trial()
    assert captured["table"] == ct.TRIAL_TABLE_NAME
    assert captured["kwargs"]["conflict_columns"] == ["nct_id", "trial_version"]
    assert captured["kwargs"]["no_progress_bar"] is True


def test_load_trials_to_db_uses_real_trial_and_updates_versioned_storage(monkeypatch):
    trial = _trial()
    calls = SimpleNamespace(upserts=[], clears=[], checked=[])
    monkeypatch.setattr(
        ct, "_get_trials_needing_refresh", lambda conn, ids, expiry_days=None: {"NCT05919264"}
    )
    monkeypatch.setattr(
        ct, "get_trials_from_api", lambda ids, progress_bar=False: [copy.deepcopy(trial)]
    )
    monkeypatch.setattr(
        ct,
        "_stored_versions_for_ids",
        lambda conn, ids: {("NCT05919264", "2026-08-17")} if calls.upserts else set(),
    )
    monkeypatch.setattr(
        ct, "batch_upsert_trial_documents", lambda conn, df: calls.upserts.append(df.copy())
    )
    monkeypatch.setattr(
        ct, "clear_nonlatest_trial_json", lambda conn, ids: calls.clears.append(list(ids))
    )
    monkeypatch.setattr(
        ct, "_mark_trials_checked", lambda conn, ids: calls.checked.append(list(ids))
    )
    monkeypatch.setattr(
        ct,
        "get_trial_documents_from_db",
        lambda conn, ids, progress_bar=True: pd.DataFrame({"nct_id": ["NCT05919264"]}),
    )
    ct.load_trials_to_db(object(), ["nct05919264"], expiry_days=7)
    assert len(calls.upserts) == 1
    row = calls.upserts[0].iloc[0]
    assert row["nct_id"] == "NCT05919264"
    assert row["trial_version"] == "2026-08-17"
    assert row.get("overall_status") == "RECRUITING"
    assert row["intervention_type"] == "DRUG"
    assert row["age"] == "ADULT"
    assert row["sex"] is None
    assert row["json_data"] == trial
    assert calls.clears == [["NCT05919264"]]
    assert calls.checked == [["NCT05919264"]]


def test_load_trials_to_db_returns_without_api_call_when_nothing_needs_refresh(monkeypatch):
    monkeypatch.setattr(ct, "_get_trials_needing_refresh", lambda *args, **kwargs: set())

    def fail(*args, **kwargs):
        raise AssertionError("API should not be called")

    monkeypatch.setattr(ct, "get_trials_from_api", fail)
    ct.load_trials_to_db(object(), ["NCT05919264"])
