from unittest.mock import Mock

import pytest
import requests

from document_tools import identifiers
from document_tools.clients import pubmed_metadata


@pytest.fixture(autouse=True)
def isolate_miss_cache(monkeypatch):
    monkeypatch.setattr(identifiers, "get_miss_status", Mock(return_value={}))
    monkeypatch.setattr(identifiers, "save_misses", Mock())
    monkeypatch.setattr(identifiers, "delete_misses", Mock())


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
        "SELECT pmid, doi FROM article_metadata WHERE doi IN (%s)",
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


def test_bulk_doi_resolution_queries_only_misses_and_verifies_all_matches(monkeypatch):
    conn = connection([{"pmid": "2", "doi": "10.1000/a"}, {"pmid": "1", "doi": "10.1000/a"}])
    session = Mock()
    session.get.return_value = search_response(["3", "4", "5", "6"])
    fetch = Mock(
        return_value=[
            {"pmid": "4", "doi": "DOI: 10.1000/B"},
            {"pmid": "3", "doi": "10.1000/b"},
            {"pmid": "5", "doi": "10.1000/c"},
            {"pmid": "6", "doi": "10.1000/unrelated"},
        ]
    )
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    result = identifiers.dois_to_pmids(
        ["10.1000/A", "https://doi.org/10.1000/a", "10.1000/b", "10.1000/c", "10.1000/missing"],
        conn,
        session=session,
    )
    assert result == {
        "10.1000/a": ["1", "2"],
        "10.1000/b": ["3", "4"],
        "10.1000/c": ["5"],
        "10.1000/missing": [],
    }
    assert list(result) == ["10.1000/a", "10.1000/b", "10.1000/c", "10.1000/missing"]
    assert (
        session.get.call_args.kwargs["params"]["term"]
        == '"10.1000/b"[aid] OR "10.1000/c"[aid] OR "10.1000/missing"[aid]'
    )
    fetch.assert_called_once_with(["3", "4", "5", "6"], conn, session)
    assert conn.execute.call_count == 1
    conn.close.assert_not_called()


def test_thousand_uncached_dois_use_twenty_searches_and_one_metadata_dispatch(monkeypatch):
    dois = [f"10.1000/{i}" for i in range(1000)]
    conn = connection()
    session = Mock()
    session.get.side_effect = [search_response([str(i)]) for i in range(1, 21)]
    fetch = Mock(return_value=[])
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    assert identifiers.dois_to_pmids(dois, conn, session=session) == {doi: [] for doi in dois}
    assert conn.execute.call_count == 5
    assert session.get.call_count == 20
    assert all(len(c.args[1]) == 200 for c in conn.execute.call_args_list)
    assert all(c.kwargs["params"]["term"].count("[aid]") == 50 for c in session.get.call_args_list)
    fetch.assert_called_once_with([str(i) for i in range(1, 21)], conn, session)


def test_cached_bulk_dois_never_search(monkeypatch):
    conn = connection([{"pmid": "1", "doi": "10.1000/a"}, {"pmid": "2", "doi": "10.1000/b"}])
    session = Mock()
    assert identifiers.dois_to_pmids(["10.1000/a", "10.1000/b"], conn, session=session) == {
        "10.1000/a": ["1"],
        "10.1000/b": ["2"],
    }
    session.get.assert_not_called()
    session.post.assert_not_called()


def test_bulk_metadata_deduplicates_pmids_across_search_batches(monkeypatch):
    session = Mock()
    session.get.side_effect = [search_response(["1", "2"]), search_response(["2", "3"])]
    fetch = Mock(return_value=[])
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    conn = connection()
    identifiers.dois_to_pmids(
        ["10.1000/a", "10.1000/b"], conn, session=session, search_batch_size=1
    )
    fetch.assert_called_once_with(["1", "2", "3"], conn, session)


def test_long_doi_queries_use_post():
    doi = "10.1000/" + "a" * 7100
    conn = connection()
    session = Mock()
    session.post.return_value = search_response()
    assert identifiers.dois_to_pmids([doi], conn, session=session) == {doi: []}
    session.get.assert_not_called()
    assert session.post.call_args.kwargs["data"]["term"] == f'"{doi}"[aid]'
    assert session.post.call_args.kwargs["expire_after"] == 604800


@pytest.mark.parametrize("size", [0, -1, 1001, True, 1.5, None])
def test_bulk_doi_batch_size_validation(size):
    with pytest.raises(ValueError, match="search_batch_size"):
        identifiers.dois_to_pmids([], search_batch_size=size)


def test_empty_bulk_inputs_never_connect(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(pubmed_metadata, "connect", connect)
    assert identifiers.dois_to_pmids([]) == {}
    assert identifiers.pmids_to_dois([]) == {}
    connect.assert_not_called()


def test_bulk_reverse_mapping_fetches_only_missing_dois_once(monkeypatch):
    conn = connection([{"pmid": "1", "doi": "10.1000/a"}, {"pmid": "2", "doi": None}])
    session = Mock()
    fetch = Mock(
        return_value=[
            {"pmid": "2", "doi": "10.1000/b"},
            {"pmid": "9", "doi": "10.1000/unrequested"},
        ]
    )
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    assert identifiers.pmids_to_dois(["1", "2", "2", "3"], conn, session=session) == {
        "1": "10.1000/a",
        "2": "10.1000/b",
        "3": None,
    }
    fetch.assert_called_once_with(["2", "3"], conn, session)
    conn.close.assert_not_called()


@pytest.mark.parametrize(
    "ids,count", [(["1", "1"], 2), (["1"], 0), (["bad"], 1), ([1], 1), ([], 10001)]
)
def test_bulk_search_rejects_inconsistent_results(ids, count):
    session = Mock()
    session.get.return_value = search_response(ids, count=count)
    with pytest.raises(ValueError):
        identifiers.dois_to_pmids(["10.1000/a"], connection(), session=session)


def test_negative_cache_reused_across_different_batches(monkeypatch):
    cached = set()
    monkeypatch.setattr(
        identifiers,
        "get_miss_status",
        lambda conn, dois, days: {d: True for d in dois if d in cached},
    )
    monkeypatch.setattr(identifiers, "save_misses", lambda conn, dois: cached.update(dois))
    session = Mock()
    session.get.return_value = search_response()
    conn = connection()
    assert identifiers.dois_to_pmids(["10.1000/a", "10.1000/b"], conn, session=session) == {
        "10.1000/a": [],
        "10.1000/b": [],
    }
    assert cached == {"10.1000/a", "10.1000/b"}
    assert identifiers.dois_to_pmids(["10.1000/b", "10.1000/c"], conn, session=session) == {
        "10.1000/b": [],
        "10.1000/c": [],
    }
    assert session.get.call_args.kwargs["params"]["term"] == '"10.1000/c"[aid]'
    assert session.get.call_count == 2
    identifiers.dois_to_pmids(["10.1000/b"], conn, session=session)
    assert session.get.call_count == 2


def test_miss_expires_at_seven_days_and_is_rechecked(monkeypatch):
    clock = [0]
    saved = {}
    monkeypatch.setattr(
        identifiers,
        "get_miss_status",
        lambda conn, dois, days: {d: saved[d] > clock[0] - days for d in dois if d in saved},
    )
    monkeypatch.setattr(
        identifiers, "save_misses", lambda conn, dois: saved.update({d: clock[0] for d in dois})
    )
    session = Mock()
    session.get.return_value = search_response()
    conn = connection()
    identifiers.doi_to_pmids("10.1000/a", conn, session=session)
    clock[0] = 6
    identifiers.doi_to_pmids("10.1000/a", conn, session=session)
    assert session.get.call_count == 1
    clock[0] = 7
    identifiers.doi_to_pmids("10.1000/a", conn, session=session)
    assert session.get.call_count == 2
    assert session.get.call_args.kwargs["force_refresh"] is True
    assert saved == {"10.1000/a": 7}


def test_expired_miss_can_become_positive(monkeypatch):
    monkeypatch.setattr(identifiers, "get_miss_status", Mock(return_value={"10.1000/a": False}))
    fetch = Mock(return_value=[{"pmid": "1", "doi": "10.1000/a"}])
    monkeypatch.setattr(identifiers, "_fetch_metadata", fetch)
    session = Mock()
    session.get.return_value = search_response(["1"])
    conn = connection()
    assert identifiers.doi_to_pmids("10.1000/a", conn, session=session) == ["1"]
    assert session.get.call_args.kwargs["force_refresh"] is True
    fetch.assert_called_once_with(["1"], conn, session, force_refresh=True)
    identifiers.delete_misses.assert_called_once_with(conn, ["10.1000/a"])
    identifiers.save_misses.assert_not_called()


def test_positive_metadata_wins_over_cached_miss():
    conn = connection([{"pmid": "1", "doi": "10.1000/a"}])
    session = Mock()
    assert identifiers.doi_to_pmids("10.1000/a", conn, session=session) == ["1"]
    identifiers.get_miss_status.assert_not_called()
    session.get.assert_not_called()


@pytest.mark.parametrize("options", [{"force_refresh": True}, {"expiry_days": 0}])
def test_miss_cache_can_be_bypassed(options):
    session = Mock()
    session.get.return_value = search_response()
    conn = connection()
    assert identifiers.doi_to_pmids("10.1000/a", conn, session=session, **options) == []
    identifiers.get_miss_status.assert_not_called()
    assert session.get.call_args.kwargs["force_refresh"] is True
    if options.get("expiry_days") == 0:
        identifiers.save_misses.assert_not_called()
    else:
        identifiers.save_misses.assert_called_once_with(conn, ["10.1000/a"])


def test_later_batch_failure_never_caches_earlier_misses():
    session = Mock()
    session.get.side_effect = [search_response(), requests.HTTPError("503")]
    with pytest.raises(requests.HTTPError):
        identifiers.dois_to_pmids(
            ["10.1000/a", "10.1000/b"], connection(), session=session, search_batch_size=1
        )
    identifiers.save_misses.assert_not_called()
    identifiers.delete_misses.assert_not_called()


def test_metadata_failure_is_not_negative_lookup(monkeypatch):
    session = Mock()
    session.get.return_value = search_response(["1"])
    monkeypatch.setattr(identifiers, "_fetch_metadata", Mock(side_effect=requests.HTTPError("503")))
    with pytest.raises(requests.HTTPError):
        identifiers.doi_to_pmids("10.1000/a", connection(), session=session)
    identifiers.save_misses.assert_not_called()


@pytest.mark.parametrize(
    "metadata", [[], [{"pmid": "1", "doi": None}], [{"pmid": "1", "doi": "invalid"}]]
)
def test_unverifiable_metadata_is_not_cached_as_miss(monkeypatch, metadata):
    session = Mock()
    session.get.return_value = search_response(["1"])
    monkeypatch.setattr(identifiers, "_fetch_metadata", Mock(return_value=metadata))
    assert identifiers.doi_to_pmids("10.1000/a", connection(), session=session) == []
    identifiers.save_misses.assert_not_called()


@pytest.mark.parametrize("days", [-1, True, 1.5, None])
def test_negative_cache_expiry_validation(days):
    with pytest.raises(ValueError, match="expiry_days"):
        identifiers.dois_to_pmids([], expiry_days=days)


def test_doi_resolution_can_avoid_persisting_candidate_metadata(monkeypatch):
    conn = connection()
    session = Mock()
    session.get.return_value = search_response(["123"])
    raw = [
        {
            "uid": "123",
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "pubdate": "2020",
            "articleids": [
                {"idtype": "pubmed", "value": "123"},
                {"idtype": "doi", "value": "10.1000/abc"},
            ],
        }
    ]
    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", Mock(return_value=raw))
    save = Mock()
    monkeypatch.setattr(pubmed_metadata, "add_metadata_to_db", save)
    assert identifiers.doi_to_pmids(
        "10.1000/abc", conn, session=session, force_refresh=True, cache_results=False
    ) == ["123"]
    save.assert_not_called()
    identifiers.save_misses.assert_not_called()
    identifiers.delete_misses.assert_not_called()
    conn.commit.assert_not_called()
    conn.close.assert_not_called()


def test_nonpersisting_doi_miss_does_not_write_negative_cache():
    conn = connection()
    session = Mock()
    session.get.return_value = search_response()
    assert (
        identifiers.doi_to_pmids(
            "10.1000/abc", conn, session=session, force_refresh=True, cache_results=False
        )
        == []
    )
    identifiers.save_misses.assert_not_called()
    identifiers.delete_misses.assert_not_called()
