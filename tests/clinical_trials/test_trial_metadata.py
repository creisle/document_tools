from __future__ import annotations

import json
from pathlib import Path

import pytest

import document_tools.clients.clinical_trials as ct

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial(name: str = "clinicaltrials_NCT05919264.json") -> dict:
    return json.loads((DATA / name).read_text())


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


def test_get_trial_version_from_real_recorded_trial():
    assert ct._get_trial_version(_trial()) == "2026-08-17"


@pytest.mark.parametrize("value", [None, "", "2026/08/17", "August 17, 2026"])
def test_get_trial_version_rejects_invalid_dates(value):
    trial = _trial()
    status = trial["protocolSection"]["statusModule"]
    status.pop("lastUpdatePostDateStruct", None)
    status["lastUpdatePostDate"] = value
    with pytest.raises(ValueError, match="valid last update post date"):
        ct._get_trial_version(trial)


def test_parse_demographics_from_recorded_trial():
    trial = _trial()

    assert ct.parse_trial_age(trial) == "ADULT"
    assert ct.parse_trial_sex(trial) is None  # API value is ALL
    assert ct.parse_intervention_types(trial) == "DRUG"
