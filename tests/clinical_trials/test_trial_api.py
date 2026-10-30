from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import document_tools.clients.clinical_trials as ct

from document_tools.clients.clinical_trials import (
    BASE_URL,
    get_all_cancer_trial_ids,
    get_open_cancer_trial_ids,
    get_trial,
    get_trials_updated_since,
)

from ..helpers import RecordedSession

DATA = Path(__file__).parent.parent / "data" / "api"

def _trial(name: str = "clinicaltrials_NCT05919264.json") -> dict:
    return json.loads((DATA / name).read_text())



def test_get_trial_from_recorded_clinicaltrials_response():
    session = RecordedSession(DATA / "clinicaltrials_NCT05919264.json")

    result = get_trial("NCT05919264", session=session)

    ident = result["protocolSection"]["identificationModule"]
    assert ident["nctId"] == "NCT05919264"
    assert "FOG-001" in ident["officialTitle"]
    assert result["protocolSection"]["statusModule"]["overallStatus"] == "RECRUITING"
    assert session.calls == [{"url": f"{BASE_URL}/studies/NCT05919264", "params": {}, "kwargs": {}}]


def test_second_real_trial_response_and_parsers():
    from document_tools.clients.clinical_trials import (
        build_trial_document,
        parse_intervention_types,
        parse_trial_age,
        parse_trial_sex,
    )

    session = RecordedSession(DATA / "clinicaltrials_NCT05267626.json")
    trial = get_trial("NCT05267626", session=session)

    assert trial["protocolSection"]["identificationModule"]["nctId"] == "NCT05267626"

    trial["nct_id"] = "NCT05267626"
    document = build_trial_document(trial)

    assert document is not None
    assert "## Eligibility Criteria" in document
    assert parse_intervention_types(trial) == "DRUG"
    assert parse_trial_age(trial) == "ADULT"
    assert parse_trial_sex(trial) is None


def _load_json(name: str) -> dict:
    return json.loads((DATA / name).read_text())


def _response(data: dict) -> Mock:
    response = Mock()
    response.json.return_value = data
    response.raise_for_status.return_value = None
    return response


class PaginatedSession:
    """
    Minimal session that snapshots request parameters before the production
    code mutates the params dict for the next page.
    """

    def __init__(self, *pages: dict):
        self._pages = iter(pages)
        self.calls: list[dict] = []

    def get(self, url: str, params=None, **kwargs):
        self.calls.append(
            {"url": url, "params": copy.deepcopy(params or {}), "kwargs": copy.deepcopy(kwargs)}
        )

        return _response(next(self._pages))


def _paginated_session(page1: dict, page2: dict) -> PaginatedSession:
    # We only want to exercise one pagination transition in these tests.
    # Real captured page-2 responses may themselves contain another token.
    page2 = copy.deepcopy(page2)
    page2.pop("nextPageToken", None)

    return PaginatedSession(page1, page2)


def _study_ids(*pages: dict) -> list[str]:
    return [
        study["protocolSection"]["identificationModule"]["nctId"]
        for page in pages
        for study in page["studies"]
    ]


def test_get_open_cancer_trial_ids_multi_page():
    page1 = _load_json("open_cancer_page1.json")
    page2 = _load_json("open_cancer_page2.json")
    session = _paginated_session(page1, page2)

    result = get_open_cancer_trial_ids(session=session)

    assert result == _study_ids(page1, page2)

    assert session.calls == [
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.overallStatus": "NOT_YET_RECRUITING,RECRUITING",
                "filter.advanced": "AREA[StudyType]Interventional",
                "query.cond": "cancer",
                "fields": "NCTId",
                "pageSize": 1000,
            },
            "kwargs": {},
        },
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.overallStatus": "NOT_YET_RECRUITING,RECRUITING",
                "filter.advanced": "AREA[StudyType]Interventional",
                "query.cond": "cancer",
                "fields": "NCTId",
                "pageSize": 1000,
                "pageToken": page1["nextPageToken"],
            },
            "kwargs": {},
        },
    ]


def test_get_all_cancer_trial_ids_multi_page():
    page1 = _load_json("all_cancer_page1.json")
    page2 = _load_json("all_cancer_page2.json")
    session = _paginated_session(page1, page2)

    result = get_all_cancer_trial_ids(session=session)

    assert result == _study_ids(page1, page2)

    assert session.calls == [
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.advanced": "AREA[StudyType]Interventional",
                "query.cond": "cancer",
                "fields": "NCTId",
                "pageSize": 1000,
            },
            "kwargs": {},
        },
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.advanced": "AREA[StudyType]Interventional",
                "query.cond": "cancer",
                "fields": "NCTId",
                "pageSize": 1000,
                "pageToken": page1["nextPageToken"],
            },
            "kwargs": {},
        },
    ]


def test_get_trials_updated_since_multi_page():
    updated_after = "2025-01-01"

    page1 = _load_json("updated_since_page1.json")
    page2 = _load_json("updated_since_page2.json")
    session = _paginated_session(page1, page2)

    result = get_trials_updated_since(updated_after, session=session)

    assert result == _study_ids(page1, page2)

    assert session.calls == [
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.advanced": (f"AREA[LastUpdatePostDate]RANGE[{updated_after},MAX]"),
                "fields": "NCTId",
                "pageSize": 1000,
            },
            "kwargs": {},
        },
        {
            "url": f"{BASE_URL}/studies",
            "params": {
                "filter.advanced": (f"AREA[LastUpdatePostDate]RANGE[{updated_after},MAX]"),
                "fields": "NCTId",
                "pageSize": 1000,
                "pageToken": page1["nextPageToken"],
            },
            "kwargs": {},
        },
    ]


@pytest.mark.parametrize("value", ["", "2025", "2025-01", "01-01-2025", "2025/01/01", "not-a-date"])
def test_get_trials_updated_since_rejects_invalid_date(value):
    session = Mock()

    with pytest.raises(ValueError):
        get_trials_updated_since(value, session=session)

    session.get.assert_not_called()


def test_get_trial_accepts_alias_and_preserves_canonical_id(tmp_path):
    fixture = json.loads((DATA / "clinicaltrials_NCT05919264.json").read_text())

    fixture["protocolSection"]["identificationModule"]["nctIdAliases"] = ["NCT99999999"]

    fixture_path = tmp_path / "clinicaltrials_alias.json"
    fixture_path.write_text(json.dumps(fixture))

    session = RecordedSession(fixture_path)

    result = get_trial("NCT99999999", session=session)

    ident = result["protocolSection"]["identificationModule"]

    assert ident["nctId"] == "NCT99999999"
    assert ident["nctIdAliases"][0] == "NCT05919264"
    assert "NCT99999999" in ident["nctIdAliases"]

    assert session.calls == [{"url": f"{BASE_URL}/studies/NCT99999999", "params": {}, "kwargs": {}}]


def test_updated_since_bounded_query_and_pagination():
    page1 = _load_json("updated_since_page1.json")
    page2 = _load_json("updated_since_page2.json")
    session = _paginated_session(page1, page2)
    assert get_trials_updated_since(
        "2026-10-16", session=session, updated_through_date="2026-10-18"
    ) == _study_ids(page1, page2)
    assert all(
        call["params"]["filter.advanced"] == "AREA[LastUpdatePostDate]RANGE[2026-10-16,2026-10-18]"
        for call in session.calls
    )


def test_updated_since_rejects_reversed_interval():
    session = Mock()
    with pytest.raises(ValueError, match="cannot precede"):
        get_trials_updated_since("2026-10-18", session=session, updated_through_date="2026-10-17")
    session.get.assert_not_called()


def test_updated_since_bypasses_default_http_cache(monkeypatch):
    page = {"studies": [{"protocolSection": {"identificationModule": {"nctId": "NCT00000001"}}}]}
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, dict(params), kwargs))
        return _response(page)

    monkeypatch.setattr("document_tools.clients.clinical_trials.DEFAULT_NCT_SESSION.get", fake_get)
    assert get_trials_updated_since("2026-10-17", updated_through_date="2026-10-18") == [
        "NCT00000001"
    ]
    assert calls[0][2] == {"force_refresh": True}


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

