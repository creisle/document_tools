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


class JsonResponse:
    def __init__(self, data: dict):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return copy.deepcopy(self._data)


class SingleResponseSession:
    def __init__(self, data: dict):
        self.data = data
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return JsonResponse(self.data)


def test_build_trial_document_rejects_missing_title(caplog):
    trial = _trial()
    identification = trial["protocolSection"]["identificationModule"]
    identification.pop("officialTitle", None)
    identification.pop("briefTitle", None)
    assert ct.build_trial_document(trial) is None
    assert "no title" in caplog.text


def test_build_trial_document_rejects_missing_description_summary_and_eligibility(caplog):
    trial = _trial()
    protocol = trial["protocolSection"]
    protocol["descriptionModule"] = {}
    protocol["eligibilityModule"].pop("eligibilityCriteria", None)
    assert ct.build_trial_document(trial) is None
    assert "eligibility" in caplog.text.lower()


def test_build_trial_document_normalizes_only_top_level_section_whitespace():
    trial = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT00000001", "briefTitle": "Trial"},
            "descriptionModule": {"briefSummary": "Summary line 1.\n\n\nSummary line 2.\n"},
            "eligibilityModule": {"eligibilityCriteria": "\nInclusion\n\n\nExclusion\n"},
            "contactsLocationsModule": {
                "locations": [{"facility": "Hospital", "city": "Vancouver", "country": "Canada"}]
            },
            "conditionsModule": {"conditions": ["Cancer"]},
            "armsInterventionsModule": {
                "interventions": [{"name": "Drug A", "armGroupLabels": ["Arm A"]}],
                "armGroups": [
                    {
                        "label": "Arm A",
                        "description": "Arm paragraph 1.\n\n\nArm paragraph 2.",
                        "interventionNames": ["Drug A"],
                    }
                ],
            },
        }
    }

    text = ct.build_trial_document(trial)

    assert text is not None
    assert "Summary line 1.\n\n\nSummary line 2." in text
    assert "Inclusion\n\n\nExclusion" in text
    assert "Arm paragraph 1.\n\n\nArm paragraph 2." in text
    assert "Summary line 2.\n\n## Eligibility Criteria" in text
    assert "Exclusion\n\n## Locations" in text
    assert "* Hospital, Vancouver, Canada\n\n## Conditions" in text
    assert "* Cancer\n\n## Interventions" in text
    assert "* Drug A (arms: Arm A)\n\n## Arms" in text
    assert text.endswith("\n")


def test_build_trial_document_skips_unlabelled_interventions_and_arms():
    trial = _trial()
    arms = trial["protocolSection"]["armsInterventionsModule"]
    arms["interventions"] = [
        {},
        {"name": "Recorded-style drug", "type": "DRUG", "armGroupLabels": ["Dose escalation"]},
    ]
    arms["armGroups"] = [
        {},
        {
            "label": "Dose escalation",
            "description": "Dose escalation description",
            "interventionNames": ["Recorded-style drug"],
        },
    ]
    text = ct.build_trial_document(trial)
    assert text is not None
    assert "* Recorded-style drug (arms: Dose escalation)" in text
    assert "### Dose escalation" in text
    assert "Dose escalation description" in text
    assert "* Recorded-style drug" in text


def test_get_trials_from_api_keeps_successes_and_logs_failures(monkeypatch, caplog):
    trial = _trial()

    def fake_get_trial(nct_id):
        if nct_id == "NCT05919264":
            return trial
        raise RuntimeError("recorded failure")

    monkeypatch.setattr(ct, "get_trial", fake_get_trial)
    result = ct.get_trials_from_api(
        ["NCT05919264", "NCT00000000"], progress_bar=False, strict=False
    )
    assert [r["protocolSection"]["identificationModule"]["nctId"] for r in result] == [
        "NCT05919264"
    ]
    assert "failed to retrieve trial NCT00000000 after 4 attempts" in caplog.text


def test_get_trial_pmids_from_real_recorded_trial(monkeypatch):
    trial = _trial()
    monkeypatch.setattr(ct, "get_trials_from_api", lambda ids: [trial])
    result = ct.get_trial_pmids(["NCT05919264"])
    assert result.to_dict("records") == [{"pmid": "39956770", "nct_id": "NCT05919264"}]


def test_parse_intervention_types_filters_blacklisted_types():
    trial = _trial()
    trial["protocolSection"]["armsInterventionsModule"]["interventions"] = [
        {"name": "Drug", "type": "DRUG"},
        {"name": "Device", "type": "DEVICE"},
        {"name": "Radiation", "type": "RADIATION"},
        {"name": "Other", "type": "OTHER"},
    ]
    assert ct.parse_intervention_types(trial) == "DRUG RADIATION"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("18 Years", 18),
        ("1 Year", 1),
        ("6 Months", 0),
        ("2 Weeks", 0),
        ("1 Day", 0),
        ("30 Minutes", 0),
        ("10 Seconds", 0),
        ("24 Hours", 0),
    ],
)
def test_parse_years_supported_units(value, expected):
    assert ct._parse_years(value) == expected


def test_parse_years_unknown_unit_returns_none(caplog):
    assert ct._parse_years("18 fortnights") is None
    assert "unable to parse years" in caplog.text


def test_parse_trial_age_pediatric_branch_from_real_trial():
    trial = _trial()
    eligibility = trial["protocolSection"]["eligibilityModule"]
    eligibility["minimumAge"] = "1 Year"
    eligibility["maximumAge"] = "17 Years"
    assert ct.parse_trial_age(trial) == "PEDIATRIC"


@pytest.mark.parametrize(
    ("sex", "expected"), [("Female", "FEMALE"), ("Male", "MALE"), ("All", None)]
)
def test_parse_trial_sex_branches(sex, expected):
    trial = _trial()
    trial["protocolSection"]["eligibilityModule"]["sex"] = sex
    assert ct.parse_trial_sex(trial) == expected


def test_get_trial_intervention_type_falls_back_when_cache_lookup_fails(monkeypatch):
    trial = _trial()
    calls = []

    def fake_get_trial(nct_id, **kwargs):
        calls.append(kwargs)
        if kwargs.get("only_if_cached"):
            raise RuntimeError("not cached")
        return trial

    monkeypatch.setattr(ct, "get_trial", fake_get_trial)
    assert ct.get_trial_intervention_type("NCT05919264") == "DRUG"
    assert calls == [{"only_if_cached": True, "max_stale": None}, {}]


def test_simplify_trial_locations_returns_unchanged_without_location_section():
    text = "# Trial\n\n## Eligibility Criteria\n\nAdults only"
    assert ct.simplify_trial_locations(text) == text


def test_simplify_trial_locations_returns_unchanged_when_under_limit():
    text = "# Trial\n\n## Locations\n\n* Vancouver, Canada\n* Seattle, United States\n\n## Conditions\n\n* Cancer\n"
    assert ct.simplify_trial_locations(text, max_locations=5) == text


def test_get_trial_version_from_real_recorded_trial():
    assert ct._get_trial_version(_trial()) == "2026-08-17"


def test_get_trial_version_supports_legacy_last_update_post_date():
    trial = _trial()
    status = trial["protocolSection"]["statusModule"]
    status.pop("lastUpdatePostDateStruct", None)
    status["lastUpdatePostDate"] = "2026-08-17"
    assert ct._get_trial_version(trial) == "2026-08-17"


@pytest.mark.parametrize("value", [None, "", "2026/08/17", "August 17, 2026"])
def test_get_trial_version_rejects_invalid_dates(value):
    trial = _trial()
    status = trial["protocolSection"]["statusModule"]
    status.pop("lastUpdatePostDateStruct", None)
    status["lastUpdatePostDate"] = value
    with pytest.raises(ValueError, match="valid last update post date"):
        ct._get_trial_version(trial)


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


@pytest.mark.parametrize(
    "stored_json",
    [
        None,
        {"protocolSection": {"statusModule": {}}},
        {"protocolSection": {"statusModule": {"studyFirstPostDateStruct": {"date": "2025-08-14"}}}},
    ],
)
def test_get_trials_omits_trial_first_posted_after_cutoff(monkeypatch, caplog, stored_json):
    trial_id = "NCT07512726"
    load_calls = []
    api_calls = []

    def fake_load(conn, ids, **kwargs):
        load_calls.append((list(ids), kwargs))

    def fake_documents(conn, ids, cutoff_date=None, progress_bar=True):
        if cutoff_date:
            return pd.DataFrame()
        return pd.DataFrame([{"nct_id": trial_id, "json_data": stored_json}])

    def fake_api(ids, **kwargs):
        api_calls.append((list(ids), kwargs))
        return [
            {
                "protocolSection": {
                    "identificationModule": {"nctId": trial_id},
                    "statusModule": {"studyFirstPostDateStruct": {"date": "2025-08-14"}},
                }
            }
        ]

    monkeypatch.setattr(ct, "load_trials_to_db", fake_load)
    monkeypatch.setattr(ct, "get_trial_documents_from_db", fake_documents)
    monkeypatch.setattr(ct, "get_trials_from_api", fake_api)
    caplog.set_level("INFO")
    result = ct.get_trials([trial_id], db_conn=object(), cutoff_date="2025-04-11", strict=True)
    assert result.empty
    assert "first publicly posted after 2025-04-11" in caplog.text
    assert trial_id in caplog.text
    assert load_calls == [
        (
            [trial_id],
            {"only_missing": True, "expiry_days": None, "force_refresh": True, "strict": True},
        )
    ]
    has_stored_date = isinstance(stored_json, dict) and bool(
        stored_json["protocolSection"]["statusModule"].get("studyFirstPostDateStruct")
    )
    if has_stored_date:
        assert api_calls == []
    else:
        assert api_calls == [([trial_id], {"force_refresh": True, "strict": True})]


@pytest.mark.parametrize("first_posted", ["2020-01-01", "2025-04-11"])
def test_get_trials_still_raises_for_missing_historical_data(monkeypatch, first_posted):
    trial_id = "NCT01234567"
    api_calls = []

    def fake_documents(conn, ids, cutoff_date=None, progress_bar=True):
        if cutoff_date:
            return pd.DataFrame()
        return pd.DataFrame([{"nct_id": trial_id, "json_data": None}])

    def fake_api(ids, **kwargs):
        api_calls.append(list(ids))
        return [
            {
                "protocolSection": {
                    "identificationModule": {"nctId": trial_id},
                    "statusModule": {"studyFirstPostDateStruct": {"date": first_posted}},
                }
            }
        ]

    monkeypatch.setattr(ct, "load_trials_to_db", lambda *args, **kwargs: None)
    monkeypatch.setattr(ct, "get_trial_documents_from_db", fake_documents)
    monkeypatch.setattr(ct, "get_trials_from_api", fake_api)
    with pytest.raises(KeyError, match="public by cutoff but missing historical versions") as exc:
        ct.get_trials([trial_id], db_conn=object(), cutoff_date="2025-04-11", strict=True)
    assert trial_id in str(exc.value)
    assert api_calls == [[trial_id]]


@pytest.mark.parametrize("strict", [True, False])
def test_get_trials_handles_unavailable_first_posted_date(monkeypatch, caplog, strict):
    trial_id = "NCT01234567"
    monkeypatch.setattr(ct, "load_trials_to_db", lambda *args, **kwargs: None)
    monkeypatch.setattr(ct, "get_trial_documents_from_db", lambda *args, **kwargs: pd.DataFrame())
    monkeypatch.setattr(
        ct,
        "get_trials_from_api",
        lambda *args, **kwargs: [
            {"protocolSection": {"identificationModule": {"nctId": trial_id}, "statusModule": {}}}
        ],
    )
    if strict:
        with pytest.raises(KeyError, match="unavailable records or first-posted dates"):
            ct.get_trials([trial_id], db_conn=object(), cutoff_date="2025-04-11", strict=True)
    else:
        result = ct.get_trials([trial_id], db_conn=object(), cutoff_date="2025-04-11", strict=False)
        assert result.empty
        assert "unavailable records or first-posted dates" in caplog.text


def test_get_trials_returns_version_on_cutoff_without_metadata_fetch(monkeypatch):
    trial_id = "NCT01234567"
    expected = pd.DataFrame(
        [
            {
                "nct_id": trial_id,
                "trial_version": "2025-04-11",
                "text": "Historical text",
                "overall_status": "RECRUITING",
            }
        ]
    )
    monkeypatch.setattr(ct, "load_trials_to_db", lambda *args, **kwargs: None)
    monkeypatch.setattr(ct, "get_trial_documents_from_db", lambda *args, **kwargs: expected)

    def fail_api(*args, **kwargs):
        raise AssertionError("API metadata lookup should not be needed")

    monkeypatch.setattr(ct, "get_trials_from_api", fail_api)
    result = ct.get_trials([trial_id], db_conn=object(), cutoff_date="2025-04-11")
    pd.testing.assert_frame_equal(result, expected)
