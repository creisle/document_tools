from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests

from document_tools.clients import pubmed_metadata

DATA = Path(__file__).parent.parent / "data" / "api"


class RecordedResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.from_cache = True

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err


class RecordedSession:
    def __init__(self, responses: dict[tuple[str, str], dict]):
        self.responses = responses
        self.calls = []

    def get(self, url, params=None, **kwargs):
        params = params or {}
        db = params.get("db")
        ids = params.get("id")
        self.calls.append((url, params, kwargs))
        payload = self.responses[(db, ids)]
        return RecordedResponse(payload)


def _load(name: str) -> dict:
    return json.loads((DATA / name).read_text())


def test_get_pubmed_metadata_from_real_single_pubmed_response():
    payload = _load("pubmed_esummary_34307865.json")
    session = RecordedSession({("pubmed", "34307865"): payload})

    records = pubmed_metadata._get_pubmed_metadata(["34307865"], session=session)

    assert len(records) == 1
    assert records[0]["uid"] == "34307865"
    assert records[0]["source"] == "PeerJ Comput Sci"
    assert records[0]["title"].startswith("The coefficient of determination R-squared")


def test_get_pubmed_metadata_from_real_pmc_response():
    payload = _load("pmc_esummary_8279135.json")
    session = RecordedSession({("pmc", "8279135"): payload})

    records = pubmed_metadata._get_pubmed_metadata(["8279135"], database="pmc", session=session)

    assert len(records) == 1
    assert records[0]["uid"] == "8279135"
    assert {x["idtype"] for x in records[0]["articleids"]} >= {"pmid", "pmcid", "doi"}


def test_get_pubmed_metadata_routes_pmid_and_pmc_ids_to_correct_databases():
    pubmed_payload = _load("pubmed_esummary_34307865.json")
    pmc_payload = _load("pmc_esummary_8279135.json")
    session = RecordedSession(
        {("pubmed", "34307865"): pubmed_payload, ("pmc", "8279135"): pmc_payload}
    )

    records = pubmed_metadata.get_pubmed_metadata(["34307865", "PMC8279135"], session=session)

    assert {record["uid"] for record in records} == {"34307865", "8279135"}
    assert {(params["db"], params["id"]) for _, params, _ in session.calls} == {
        ("pubmed", "34307865"),
        ("pmc", "8279135"),
    }


def test_get_pubmed_metadata_ignores_invalid_identifier(caplog):
    payload = _load("pubmed_esummary_34307865.json")
    session = RecordedSession({("pubmed", "34307865"): payload})

    records = pubmed_metadata.get_pubmed_metadata(
        ["34307865", "not-an-article-id"], session=session
    )

    assert len(records) == 1
    assert records[0]["uid"] == "34307865"
    assert "non pubmed/PMC ids" in caplog.text


def test_normalize_real_pubmed_metadata():
    payload = _load("pubmed_esummary_34307865.json")
    raw = [payload["result"]["34307865"]]

    df = pubmed_metadata._normalize_pubmed_metadata(raw)

    assert set(df.columns) == set(pubmed_metadata.TABLE_INPUT_COLS)
    row = df.iloc[0]
    assert row["pmid"] == "34307865"
    assert row["pmcid"] == "PMC8279135"
    assert row["doi"] == "10.7717/peerj-cs.623"
    assert row["journal"] == "PeerJ Comput Sci"
    assert row["pubdate"] == "2021"
    assert row["pubtype"] == "Journal Article"
    assert row["title"].startswith("The coefficient of determination R-squared")


def test_normalize_real_multi_pubmed_response():
    payload = _load("pubmed_esummary_multiple.json")
    raw = [payload["result"][uid] for uid in payload["result"]["uids"]]

    df = pubmed_metadata._normalize_pubmed_metadata(raw)

    assert set(df["pmid"]) == {"34307865", "32897884", "31971751"}

    peerj = df.set_index("pmid").loc["34307865"]
    assert peerj["pmcid"] == "PMC8279135"
    assert peerj["doi"] == "10.7717/peerj-cs.623"

    jci = df.set_index("pmid").loc["32897884"]
    assert jci["pmcid"] == "PMC7685753"
    assert jci["doi"] == "10.1172/JCI139682"
    assert "Journal Article" in jci["pubtype"]

    statpearls = df.set_index("pmid").loc["31971751"]
    assert statpearls["pmcid"] == ""
    assert statpearls["doi"] == ""
    assert statpearls["pubtype"] == "Study Guide"


def test_normalize_empty_metadata_returns_expected_columns():
    df = pubmed_metadata._normalize_pubmed_metadata([])

    assert df.empty
    assert list(df.columns) == pubmed_metadata.TABLE_INPUT_COLS


def test_get_pubmed_metadata_propagates_http_error():
    class ErrorSession:
        def get(self, *args, **kwargs):
            return RecordedResponse({}, status_code=404)

    with pytest.raises(requests.HTTPError):
        pubmed_metadata._get_pubmed_metadata(["34307865"], session=ErrorSession())


def test_add_metadata_to_db_uses_expected_upsert(monkeypatch):
    payload = _load("pubmed_esummary_34307865.json")
    df = pubmed_metadata._normalize_pubmed_metadata([payload["result"]["34307865"]])
    captured = {}

    def fake_append_df_to_sql(dataframe, table, conn, **kwargs):
        captured["df"] = dataframe.copy()
        captured["table"] = table
        captured["conn"] = conn
        captured["kwargs"] = kwargs
        return len(dataframe)

    monkeypatch.setattr(pubmed_metadata, "append_df_to_sql", fake_append_df_to_sql)
    conn = object()

    count = pubmed_metadata.add_metadata_to_db(conn, df)

    assert count == 1
    assert captured["table"] == pubmed_metadata.TABLE_NAME
    assert captured["conn"] is conn
    assert captured["kwargs"]["conflict_columns"] == ["pmid"]
    assert captured["kwargs"]["update_columns"] == [
        "doi",
        "journal",
        "pmcid",
        "pubdate",
        "epubdate",
        "pubdate_search",
        "pubtype",
        "title",
    ]
    assert captured["df"].iloc[0]["pmid"] == "34307865"


def test_load_metadata_from_api_skips_existing_real_article(monkeypatch):
    class FakeResult:
        def fetchall(self):
            return [{"pmid": "34307865", "pmcid": "PMC8279135"}]

    class FakeConn:
        def execute(self, *args, **kwargs):
            return FakeResult()

    def fail_if_called(*args, **kwargs):
        raise AssertionError("API should not be called for existing metadata")

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", fail_if_called)

    pubmed_metadata.load_metadata_from_api(FakeConn(), ["34307865", "PMC8279135"])


def test_load_metadata_from_api_normalizes_and_inserts_real_response(monkeypatch):
    payload = _load("pubmed_esummary_34307865.json")
    raw = [payload["result"]["34307865"]]
    inserted = {}

    class FakeResult:
        def fetchall(self):
            return []

    class FakeConn:
        def execute(self, *args, **kwargs):
            return FakeResult()

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", lambda *args, **kwargs: raw)

    def fake_add_metadata_to_db(conn, df):
        inserted["df"] = df.copy()
        return len(df)

    monkeypatch.setattr(pubmed_metadata, "add_metadata_to_db", fake_add_metadata_to_db)

    pubmed_metadata.load_metadata_from_api(FakeConn(), ["34307865"])

    assert len(inserted["df"]) == 1
    assert inserted["df"].iloc[0]["pmid"] == "34307865"
    assert inserted["df"].iloc[0]["pmcid"] == "PMC8279135"
