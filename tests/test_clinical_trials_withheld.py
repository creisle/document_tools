"""Unit tests for withholding trial versions without losing their stored history."""

from copy import deepcopy
from unittest.mock import Mock

import pandas as pd
import pytest

import document_tools.clients.clinical_trials as ct

WITHHELD_ID = "NCT01414491"
PUBLIC_ID = "NCT00000002"


def trial_record(nct_id=WITHHELD_ID, status="WITHHELD", version="2026-10-16"):
    """Make a small API record; withheld records intentionally lack document content."""
    protocol = {
        "identificationModule": {"nctId": nct_id, "briefTitle": "Device trial"},
        "statusModule": {
            "overallStatus": status,
            "lastUpdatePostDateStruct": {"date": version},
            "studyFirstPostDateStruct": {"date": "2011-08-11"},
        },
    }
    if status != "WITHHELD":
        protocol["descriptionModule"] = {"briefSummary": "Public trial summary."}
    return {"protocolSection": protocol}


def stored_record(nct_id=WITHHELD_ID, status="WITHHELD", version="2026-10-16"):
    return {
        "nct_id": nct_id,
        "trial_version": version,
        "overall_status": status,
        "text": "" if status == "WITHHELD" else "Public trial document",
        "json_data": trial_record(nct_id, status, version),
        "intervention_type": None,
        "age": None,
        "sex": None,
    }


class VersionStore:
    """Mock the persistence boundary, retaining every version written by ingestion."""

    def __init__(self):
        self.rows = {}

    def upsert(self, conn, frame):
        for row in frame.to_dict("records"):
            self.rows[(row["nct_id"], row["trial_version"])] = deepcopy(row)

    def keys(self, conn, ids):
        return {key for key in self.rows if key[0] in ids}

    def documents(self, conn, nct_ids=None, cutoff_date=None, **kwargs):
        selected = {}
        for (nct_id, version), row in sorted(self.rows.items()):
            if nct_ids is not None and nct_id not in nct_ids:
                continue
            if cutoff_date is None or version <= cutoff_date:
                selected[nct_id] = deepcopy(row)
        return pd.DataFrame.from_records(list(selected.values()))

    def selected(self, conn, cutoff_date):
        return self.documents(conn, cutoff_date=cutoff_date).to_dict("records")


@pytest.fixture
def storage(monkeypatch):
    store = VersionStore()
    monkeypatch.setattr(ct, "_stored_versions_for_ids", store.keys)
    monkeypatch.setattr(ct, "batch_upsert_trial_documents", store.upsert)
    monkeypatch.setattr(ct, "get_trial_documents_from_db", store.documents)
    monkeypatch.setattr(ct, "_selected_trial_versions", store.selected)
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", Mock())
    monkeypatch.setattr(ct, "_mark_trials_checked", Mock())
    monkeypatch.setattr(ct, "get_trials_from_api", Mock(return_value=[trial_record()]))
    # These parse optional public content. No live APIs or database are used.
    monkeypatch.setattr(ct, "parse_intervention_types", Mock(return_value=None))
    monkeypatch.setattr(ct, "parse_trial_sex", Mock(return_value=None))
    monkeypatch.setattr(ct, "parse_trial_age", Mock(return_value=None))
    monkeypatch.setattr(ct, "extract_trial_conditions", Mock(return_value=[]))
    monkeypatch.setattr(ct, "extract_trial_drugs", Mock(return_value=[]))
    return store


@pytest.mark.parametrize(
    "status,expected",
    [("WITHHELD", True), ("RECRUITING", False), ("WITHDRAWN", False), (None, False)],
)
def test_explicit_status_identifies_withheld_trial(status, expected):
    assert ct.is_withheld_trial(trial_record(status=status)) is expected


def test_missing_status_or_redacted_text_is_not_enough():
    assert not ct.is_withheld_trial({})
    trial = trial_record(status="RECRUITING")
    trial["protocolSection"]["identificationModule"]["briefTitle"] = "[Redacted]"
    trial["protocolSection"]["statusModule"]["delayedPosting"] = True
    assert not ct.is_withheld_trial(trial)


@pytest.mark.parametrize("skip_existing_versions", [True, False])
def test_withheld_snapshot_is_stored_and_marked_checked(
    storage, monkeypatch, skip_existing_versions
):
    builder = Mock(side_effect=AssertionError("Withheld trial must bypass document builder"))
    monkeypatch.setattr(ct, "build_trial_document", builder)
    ct.load_trials_to_db(
        object(),
        [WITHHELD_ID],
        only_missing=False,
        strict=True,
        skip_existing_versions=skip_existing_versions,
    )
    saved = storage.rows[(WITHHELD_ID, "2026-10-16")]
    assert saved["text"] == ""
    assert saved["overall_status"] == "WITHHELD"
    assert saved["json_data"] == trial_record()
    assert saved["conditions"] == saved["drugs"] == []
    assert saved["intervention_type"] is saved["sex"] is saved["age"] is None
    builder.assert_not_called()
    ct._mark_trials_checked.assert_called_once()
    assert ct._mark_trials_checked.call_args.args[1] == [WITHHELD_ID]


def test_other_document_building_failures_still_raise(storage, monkeypatch):
    ct.get_trials_from_api.return_value = [trial_record(status="RECRUITING")]
    monkeypatch.setattr(ct, "build_trial_document", Mock(return_value=None))
    with pytest.raises(ValueError, match="failed to build trial document"):
        ct.load_trials_to_db(object(), [WITHHELD_ID], only_missing=False, strict=True)
    assert not storage.rows
    ct._mark_trials_checked.assert_not_called()


def test_existing_withheld_version_is_not_reinserted(storage):
    row = stored_record()
    storage.rows[(WITHHELD_ID, row["trial_version"])] = row
    stats = ct.load_trials_to_db(object(), [WITHHELD_ID], only_missing=False, strict=True)
    assert stats["unchanged_versions"] == 1
    assert len(storage.rows) == 1


@pytest.fixture
def history(storage, monkeypatch):
    for row in [
        stored_record(status="RECRUITING", version="2026-09-01"),
        stored_record(),
        stored_record(PUBLIC_ID, "RECRUITING"),
    ]:
        storage.rows[(row["nct_id"], row["trial_version"])] = row
    monkeypatch.setattr(ct, "load_trials_to_db", Mock())
    monkeypatch.setattr(ct, "_normalized_source_condition_names", Mock(return_value=set()))
    # Include old and withheld keys so search filtering cannot succeed just because
    # withheld snapshots have no condition terms.
    monkeypatch.setattr(ct, "_search_condition_keys", Mock(return_value=set(storage.rows)))
    return storage


def test_search_excludes_latest_withheld_without_falling_back_to_old_version(history):
    result = ct.search_trials(["cancer"], db_conn=object(), sync=False)
    assert result.nct_id.tolist() == [PUBLIC_ID]
    eligible = ct._search_condition_keys.call_args.args[-1]
    assert all(nct_id != WITHHELD_ID for nct_id, _ in eligible)


def test_explicit_withheld_status_does_not_bypass_exclusion(history):
    result = ct.search_trials(["cancer"], db_conn=object(), status="WITHHELD", sync=False)
    assert result.empty


@pytest.mark.parametrize(
    "cutoff,expected", [("2026-10-15", [WITHHELD_ID]), ("2026-10-16", [PUBLIC_ID])]
)
def test_search_filters_after_cutoff_version_selection(history, cutoff, expected):
    result = ct.search_trials(["cancer"], db_conn=object(), cutoff_date=cutoff, sync=False)
    assert result.nct_id.tolist() == expected


def test_get_trials_excludes_withheld_without_strict_missing_error(history):
    result = ct.get_trials([WITHHELD_ID, PUBLIC_ID], db_conn=object(), strict=True)
    assert result.nct_id.tolist() == [PUBLIC_ID]


def test_only_withheld_returns_empty_without_strict_error(history):
    assert ct.get_trials([WITHHELD_ID], db_conn=object(), strict=True).empty


@pytest.mark.parametrize("cutoff,expected_count", [("2026-10-15", 1), ("2026-10-16", 0)])
def test_get_trials_respects_historical_cutoff(history, cutoff, expected_count):
    result = ct.get_trials([WITHHELD_ID], db_conn=object(), cutoff_date=cutoff, strict=True)
    assert len(result) == expected_count
    if expected_count:
        assert result.iloc[0].trial_version == "2026-09-01"


def test_genuinely_missing_trial_still_raises(history):
    with pytest.raises(KeyError, match="failed to load/retrieve"):
        ct.get_trials(["NCT99999999"], db_conn=object(), strict=True)


def test_null_status_is_not_excluded(history):
    history.rows[(PUBLIC_ID, "2026-10-16")]["overall_status"] = None
    result = ct.get_trials([PUBLIC_ID], db_conn=object(), strict=True)
    assert result.nct_id.tolist() == [PUBLIC_ID]


def test_later_public_version_becomes_eligible_again(storage, monkeypatch):
    ct.load_trials_to_db(object(), [WITHHELD_ID], only_missing=False, strict=True)
    ct.get_trials_from_api.return_value = [trial_record(status="RECRUITING", version="2026-10-20")]
    ct.load_trials_to_db(object(), [WITHHELD_ID], only_missing=False, strict=True)
    assert storage.rows[(WITHHELD_ID, "2026-10-16")]["overall_status"] == "WITHHELD"
    monkeypatch.setattr(ct, "load_trials_to_db", Mock())
    result = ct.get_trials([WITHHELD_ID], db_conn=object(), strict=True)
    assert result.iloc[0].overall_status == "RECRUITING"
    assert result.iloc[0].trial_version == "2026-10-20"
    monkeypatch.setattr(ct, "_normalized_source_condition_names", Mock(return_value=set()))
    monkeypatch.setattr(ct, "_search_condition_keys", Mock(return_value=set(storage.rows)))
    result = ct.search_trials(["cancer"], db_conn=object(), sync=False)
    assert result.nct_id.tolist() == [WITHHELD_ID]
