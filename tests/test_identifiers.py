from unittest.mock import Mock

import pytest
import requests

from document_tools import identifiers
from document_tools.clients import pubmed_metadata


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" 10.1000/ABC ", "10.1000/abc"),
        ("DOI: 10.1000/ABC", "10.1000/abc"),
        ("https://doi.org/10.1000/ABC", "10.1000/abc"),
        ("HTTP://DX.DOI.ORG/10.1000/ABC", "10.1000/abc"),
        ("https://doi.org/10.1000%2FABC%28x%29?utm_source=test#section", "10.1000/abc(x)"),
        ("10.1000/a;b(c).", "10.1000/a;b(c)."),
        ("10.1000/a%2Fb", "10.1000/a%2fb"),
        ("10.1000/a?b#c", "10.1000/a?b#c"),
    ],
)
def test_normalize_doi(value, expected):
    assert identifiers.normalize_doi(value) == expected
    assert identifiers.normalize_doi(expected) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        "",
        "123",
        "10.100/a",
        "10.1000/",
        "10.1000/a b",
        "https://example.com/10.1000/a",
        "10.1000/a\x00",
        "10.1000/a\x7f",
    ],
)
def test_normalize_doi_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        identifiers.normalize_doi(value)


def connection(rows=()):
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = list(rows)
    return conn


def search_response(ids=(), count=None):
    response = Mock()
    response.json.return_value = {
        "esearchresult": {"idlist": list(ids), "count": str(len(ids) if count is None else count)}
    }
    return response


def test_doi_to_pmids_uses_cache_and_preserves_ambiguity():
    conn = connection(
        [
            {"pmid": "20", "doi": "10.1000/abc"},
            {"pmid": "3", "doi": "10.1000/abc"},
            {"pmid": "PMC5", "doi": "10.1000/abc"},
        ]
    )
    session = Mock()
    assert identifiers.doi_to_pmids("10.1000/abc", conn, session=session) == ["3", "20"]
    session.get.assert_not_called()
    conn.close.assert_not_called()
    assert conn.execute.call_args.args == (
        "SELECT pmid, doi FROM article_metadata WHERE doi = %s",
        ["10.1000/abc"],
    )


def test_doi_search_verifies_results_and_caches_metadata(monkeypatch):
    conn = connection()
    session = Mock()
    session.get.return_value = search_response(["1", "2", "3"])
    raw = [
        {
            "uid": pmid,
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "pubdate": "2026",
            "articleids": [{"idtype": "pubmed", "value": pmid}, {"idtype": "doi", "value": doi}],
        }
        for pmid, doi in [("1", "10.1000/ABC"), ("2", "10.1000/wrong"), ("3", "10.1000/abc")]
    ]
    fetch = Mock(return_value=raw)
    save = Mock()
    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", fetch)
    monkeypatch.setattr(pubmed_metadata, "add_metadata_to_db", save)
    assert identifiers.doi_to_pmids("https://doi.org/10.1000/ABC", conn, session=session) == [
        "1",
        "3",
    ]
    assert session.get.call_args.kwargs["params"]["term"] == '"10.1000/abc"[aid]'
    assert session.get.call_args.kwargs["expire_after"] == 604800
    fetch.assert_called_once_with(["1", "2", "3"], raise_on_error=True, session=session)
    assert save.call_args.args[1][0]["doi"] == "10.1000/abc"


def test_doi_search_paginates(monkeypatch):
    session = Mock()
    session.get.side_effect = [search_response(["1"], count=2), search_response(["2"], count=2)]
    fetch = Mock(return_value=[{"pmid": "2", "doi": "10.1000/abc"}])
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    assert identifiers.doi_to_pmids("10.1000/abc", connection(), session=session) == ["2"]
    assert session.get.call_args_list[1].kwargs["params"]["retstart"] == 1
    assert fetch.call_args.args[0] == ["1", "2"]


def test_doi_search_no_match_does_not_fetch_metadata(monkeypatch):
    session = Mock()
    session.get.return_value = search_response()
    fetch = Mock()
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    assert identifiers.doi_to_pmids("10.1000/abc", connection(), session=session) == []
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"esearchresult": {"ERROR": "failure"}},
        {"esearchresult": {"errorlist": {"fieldsnotfound": ["bad"]}}},
    ],
)
def test_doi_search_api_errors_propagate(payload):
    session = Mock()
    session.get.return_value.json.return_value = payload
    with pytest.raises(ValueError, match="search failed"):
        identifiers.doi_to_pmids("10.1000/abc", connection(), session=session)


def test_doi_search_http_error_closes_owned_connection(monkeypatch):
    conn = connection()
    monkeypatch.setattr(pubmed_metadata, "connect", lambda: conn)
    session = Mock()
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("503")
    with pytest.raises(requests.HTTPError):
        identifiers.doi_to_pmids("10.1000/abc", session=session)
    conn.close.assert_called_once_with()


def test_pmid_to_doi_cached():
    conn = connection([{"pmid": "123", "doi": "https://doi.org/10.1000/ABC"}])
    session = Mock()
    assert identifiers.pmid_to_doi("123", conn, session=session) == "10.1000/abc"
    session.get.assert_not_called()
    conn.close.assert_not_called()


@pytest.mark.parametrize("rows", [[], [{"pmid": "123", "doi": ""}]])
def test_pmid_to_doi_fetches_missing_doi(monkeypatch, rows):
    fetch = Mock(return_value=[{"pmid": "123", "doi": "DOI: 10.1000/ABC"}])
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    conn = connection(rows)
    session = Mock()
    assert identifiers.pmid_to_doi("123", conn, session=session) == "10.1000/abc"
    fetch.assert_called_once_with(["123"], conn, session)


@pytest.mark.parametrize(
    "rows", [[], [{"pmid": "123", "doi": None}], [{"pmid": "999", "doi": "10.1000/abc"}]]
)
def test_pmid_to_doi_unavailable(monkeypatch, rows):
    monkeypatch.setattr(identifiers, "_fetch_metadata", lambda *args: rows)
    assert identifiers.pmid_to_doi("123", connection(), session=Mock()) is None


@pytest.mark.parametrize("pmid", ["", "PMC123", "10.1000/abc", " 123 ", 123, None])
def test_pmid_to_doi_rejects_invalid_ids(pmid):
    with pytest.raises(ValueError, match="Invalid PMID"):
        identifiers.pmid_to_doi(pmid)


def test_pmid_to_doi_closes_owned_connection(monkeypatch):
    conn = connection([{"pmid": "123", "doi": "10.1000/abc"}])
    monkeypatch.setattr(pubmed_metadata, "connect", lambda: conn)
    assert identifiers.pmid_to_doi("123", session=Mock()) == "10.1000/abc"
    conn.close.assert_called_once_with()


def test_doi_search_phrase_not_found_is_missing_match():
    session = Mock()
    response = search_response()
    response.json.return_value["esearchresult"]["errorlist"] = {"phrasesnotfound": ["10.1000/abc"]}
    session.get.return_value = response
    assert identifiers.doi_to_pmids("10.1000/abc", connection(), session=session) == []


def test_doi_search_incomplete_page_raises():
    session = Mock()
    session.get.return_value = search_response(count=1)
    with pytest.raises(ValueError, match="incomplete"):
        identifiers.doi_to_pmids("10.1000/abc", connection(), session=session)


def test_doi_search_top_level_api_error():
    session = Mock()
    session.get.return_value.json.return_value = {"error": "API rate limit exceeded"}
    with pytest.raises(ValueError, match="search failed"):
        identifiers.doi_to_pmids("10.1000/abc", connection(), session=session)
