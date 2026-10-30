from __future__ import annotations

import pandas as pd
import pytest

import document_tools.clients.clinical_trials as ct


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
