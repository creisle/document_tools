# ruff: noqa: S106 -- deliberately fake authentication credentials
from unittest.mock import Mock

import pytest
import requests

from document_tools.clients import _crossref_http as crossref_http
from document_tools.clients import crossref
from document_tools.clients import crossref_search as search
from document_tools.clients.crossref_abstracts import (
    cache_work_records as actual_cache_work_records,
)
from document_tools.config import CrossrefConfig
from document_tools.db import crossref as crossref_db


@pytest.fixture(autouse=True)
def page_cache(monkeypatch):
    cache = Mock()
    monkeypatch.setattr(search, "cache_work_records", cache)
    return cache


def response(dois=(), total=None, cursor=None):
    reply = Mock()
    reply.status_code = 200
    reply.json.return_value = {
        "status": "ok",
        "message-type": "work-list",
        "message": {
            "items": [{"DOI": doi} for doi in dois],
            "total-results": len(dois) if total is None else total,
            "next-cursor": cursor,
        },
    }
    return reply


def test_search_page_normalizes_and_passes_query_verbatim(monkeypatch):
    monkeypatch.setattr(crossref_http, "CROSSREF_CONFIG", CrossrefConfig())
    session = Mock()
    session.get.return_value = response(["10.1000/ABC"], 10, "next")
    assert search.search_req(" BB102 cancer ", rows=5, session=session, conn=Mock()) == (
        ["10.1000/abc"],
        10,
        "next",
    )
    params = session.get.call_args.kwargs["params"]
    assert params["query"] == "BB102 cancer"
    assert "select" not in params
    assert params["sort"] == "score" and params["order"] == "desc"
    assert params["rows"] == 5 and params["cursor"] == "*"


def test_search_uses_lower_rate_adapter(monkeypatch):
    session = Mock()
    session.get.return_value = response()
    factory = Mock(return_value=session)
    monkeypatch.setattr(search, "_default_session", factory)
    assert search.search_req("cancer") == ([], 0, None)
    factory.assert_called_once_with(per_second=1)


def test_search_uses_shared_auth_and_filters(monkeypatch):
    monkeypatch.setattr(
        crossref_http,
        "CROSSREF_CONFIG",
        CrossrefConfig(api_token="example-token", mailto="user@example.org"),
    )
    session = Mock()
    session.get.return_value = response()
    search.search_req(
        "cancer", session=session, filters={"type": "journal-article", "has-abstract": True}
    )
    kwargs = session.get.call_args.kwargs
    assert kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer example-token"
    assert kwargs["params"]["mailto"] == "user@example.org"
    assert kwargs["params"]["filter"] == "has-abstract:true,type:journal-article"
    assert kwargs["expire_after"] == 604800


def test_search_forwards_override_cache_options():
    session = Mock()
    session.get.return_value = response()
    search.search_req(
        "cancer",
        session=session,
        api_token="override",
        mailto="other@example.org",
        force_refresh=True,
        expire_after=123,
        query_field="query.title",
    )
    kwargs = session.get.call_args.kwargs
    assert kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer override"
    assert kwargs["params"]["query.title"] == "cancer"
    assert kwargs["force_refresh"] is True and kwargs["expire_after"] == 123


def test_keyword_search_paginates_and_keeps_parameters_fixed(monkeypatch):
    fetch = Mock(
        side_effect=[
            (["10.1000/a", "10.1000/b"], 9, "cursor1"),
            (["10.1000/c", "10.1000/d"], 9, "cursor2"),
        ]
    )
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", max_citations=3, page_size=2) == [
        "10.1000/a",
        "10.1000/b",
        "10.1000/c",
    ]
    assert fetch.call_args_list[0].kwargs["cursor"] == "*"
    assert fetch.call_args_list[1].kwargs["cursor"] == "cursor1"
    assert [call.kwargs["rows"] for call in fetch.call_args_list] == [2, 2]
    assert fetch.call_args_list[0].kwargs.keys() == fetch.call_args_list[1].kwargs.keys()


def test_unlimited_search_stops_at_partial_page(monkeypatch):
    fetch = Mock(
        side_effect=[(["10.1000/a", "10.1000/b"], 10, "cursor1"), (["10.1000/c"], 10, "cursor2")]
    )
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", max_citations=None, page_size=2) == [
        "10.1000/a",
        "10.1000/b",
        "10.1000/c",
    ]
    assert fetch.call_count == 2


def test_keyword_search_deduplicates_across_pages(monkeypatch):
    fetch = Mock(
        side_effect=[
            (["10.1000/a", "10.1000/b"], 4, "next"),
            (["10.1000/b", "10.1000/c"], 4, "next"),
        ]
    )
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", max_citations=None, page_size=2) == [
        "10.1000/a",
        "10.1000/b",
        "10.1000/c",
    ]


def test_search_supports_zero_and_empty_hits(monkeypatch):
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", max_citations=0) == []
    fetch.assert_not_called()
    assert search.crossref_keyword_search("cancer") == []
    fetch.assert_called_once()


def test_keyword_search_has_abstract_preserves_caller_filters(monkeypatch):
    filters = {"type": "journal-article", "from-pub-date": "2020-01-01"}
    original = dict(filters)
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    search.crossref_keyword_search("cancer", has_abstract=True, filters=filters)
    assert filters == original
    assert fetch.call_args.kwargs["filters"] == original | {"has-abstract": True}


def test_has_abstract_filter_conflict():
    with pytest.raises(ValueError, match="conflicts"):
        search.crossref_keyword_search("cancer", has_abstract=True, filters={"has-abstract": False})


@pytest.mark.parametrize("limit", [-1, 1.5, True, "10"])
def test_keyword_search_invalid_limits(limit):
    with pytest.raises(ValueError, match="max_citations"):
        search.crossref_keyword_search("cancer", max_citations=limit)


@pytest.mark.parametrize("keyword", ["", " ", None, 123])
def test_keyword_search_invalid_keyword(keyword):
    with pytest.raises(ValueError, match="keyword"):
        search.crossref_keyword_search(keyword)


@pytest.mark.parametrize("rows", [0, 1001, -1, True])
def test_invalid_page_size(rows):
    with pytest.raises(ValueError):
        search.search_req("cancer", rows=rows)
    with pytest.raises(ValueError):
        search.crossref_keyword_search("cancer", page_size=rows)


def test_no_progress_raises_instead_of_looping(monkeypatch):
    fetch = Mock(side_effect=[(["10.1000/a"], 99, "next"), (["10.1000/a"], 99, "next")])
    monkeypatch.setattr(search, "search_req", fetch)
    with pytest.raises(ValueError, match="no progress"):
        search.crossref_keyword_search("cancer", max_citations=None, page_size=1)


def test_missing_cursor_before_end_raises(monkeypatch):
    monkeypatch.setattr(search, "search_req", Mock(return_value=(["10.1000/a"], 99, None)))
    with pytest.raises(ValueError, match="incomplete"):
        search.crossref_keyword_search("cancer", max_citations=None, page_size=1)


def test_auth_failure_propagates_without_anonymous_retry():
    session = Mock()
    session.get.return_value = response()
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("401")
    with pytest.raises(requests.HTTPError):
        search.search_req("cancer", session=session)
    assert session.get.call_count == 1


@pytest.mark.parametrize(
    "message",
    [
        None,
        {},
        {"items": [], "total-results": -1},
        {"items": [], "total-results": "1"},
        {"items": [None], "total-results": 1},
        {"items": [{"DOI": "bad"}], "total-results": 1},
        {"items": [], "total-results": 1, "next-cursor": 5},
    ],
)
def test_malformed_api_page_raises(message):
    session = Mock()
    reply = response()
    reply.json.return_value["message"] = message
    session.get.return_value = reply
    with pytest.raises(ValueError):
        search.search_req("cancer", session=session)


def test_removed_bibliographic_query_rejected():
    with pytest.raises(ValueError, match="query field"):
        search.search_req("cancer", query_field="query.bibliographic")


def test_search_facade_exports():
    assert crossref.crossref_keyword_search is search.crossref_keyword_search
    assert crossref.search_req is search.search_req


def test_search_caches_full_work_record_and_leaves_supplied_connection_open(page_cache):
    session = Mock()
    reply = response(["10.1000/ABC"])
    work = {
        "DOI": "10.1000/ABC",
        "abstract": "<jats:p>Actual abstract.</jats:p>",
        "title": ["Title"],
    }
    reply.json.return_value["message"]["items"] = [work]
    session.get.return_value = reply
    conn = Mock()
    dois, _, _ = search.search_req("cancer", session=session, conn=conn)
    assert dois == ["10.1000/abc"]
    page_cache.assert_called_once_with(conn, [work])
    conn.close.assert_not_called()


def test_search_owns_connection_and_closes_on_cache_failure(monkeypatch, page_cache):
    conn = Mock()
    monkeypatch.setattr(search, "connect", lambda: conn)
    session = Mock()
    session.get.return_value = response(["10.1000/a"])
    page_cache.side_effect = RuntimeError("DB failed")
    with pytest.raises(RuntimeError, match="DB failed"):
        search.search_req("cancer", session=session)
    conn.close.assert_called_once_with()


def test_search_with_no_hits_does_not_connect(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(search, "connect", connect)
    session = Mock()
    session.get.return_value = response()
    search.search_req("cancer", session=session)
    connect.assert_not_called()


def test_search_forwards_connection_across_pages(monkeypatch):
    conn = Mock()
    fetch = Mock(side_effect=[(["10.1000/a"], 2, "next"), (["10.1000/b"], 2, None)])
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", max_citations=None, page_size=1, conn=conn) == [
        "10.1000/a",
        "10.1000/b",
    ]
    assert all(call.kwargs["conn"] is conn for call in fetch.call_args_list)
    conn.close.assert_not_called()


def test_search_cache_is_reused_by_unified_abstract_retrieval(monkeypatch):
    from datetime import UTC, datetime

    from document_tools import articles
    from document_tools.clients import crossref_abstracts

    # Restore the real cache helper replaced by this file's isolation fixture.
    monkeypatch.setattr(search, "cache_work_records", actual_cache_work_records)
    store = {}

    def read(conn, dois=None):
        return [store[doi].copy() for doi in dois if doi in store]

    def write(df, table, conn, **kwargs):
        for row in df.to_dict("records"):
            store[row["doi"]] = row | {"id": 10, "last_updated_at": datetime.now(UTC)}
        return len(df)

    monkeypatch.setattr(crossref_abstracts, "get_abstracts_from_db", read)
    monkeypatch.setattr(crossref_db, "append_df_to_sql", write)
    monkeypatch.setattr(crossref_db, "get_abstracts_from_db", read)
    fetch_work = Mock(side_effect=AssertionError("Unnecessary single DOI API fetch"))
    monkeypatch.setattr(crossref_abstracts, "fetch_works_from_api", fetch_work)
    monkeypatch.setattr(articles, "_dois_to_pmids", Mock(return_value={"10.1000/a": []}))
    monkeypatch.setattr(articles, "_get_crossref_abstracts", crossref_abstracts.get_abstracts)
    session = Mock()
    reply = response(["10.1000/a"])
    reply.json.return_value["message"]["items"][0].update(
        {
            "abstract": "<jats:sec><jats:title>Results</jats:title><jats:p>Drug response observed.</jats:p></jats:sec>",
            "title": ["Search title"],
            "container-title": ["Search journal"],
        }
    )
    session.get.return_value = reply
    conn = Mock()
    dois = search.crossref_keyword_search("drug response", conn=conn, session=session)
    result = articles.get_abstracts(dois, conn=conn, strict=True)
    assert result.iloc[0]["source"] == "crossref"
    assert result.iloc[0]["title"] == "Search title"
    assert "Drug response observed." in result.iloc[0]["text"]
    assert "Results:" in result.iloc[0]["md"]
    fetch_work.assert_not_called()
    assert session.get.call_count == 1
    conn.close.assert_not_called()


@pytest.mark.parametrize("cached", [False, True])
def test_search_request_logged_only_when_not_cached(caplog, cached):
    import logging

    session = Mock()
    reply = response()
    reply.from_cache = cached
    reply.url = "https://api.crossref.org/works?query=KRAS+mutation&rows=1000"
    session.get.return_value = reply
    with caplog.at_level(logging.INFO):
        search.search_req("KRAS mutation", session=session)
    assert (f"GET {reply.url}" in caplog.text) is (not cached)


def test_keyword_search_requires_abstract_by_default(monkeypatch):
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer") == []
    assert fetch.call_args.kwargs["filters"] == {"has-abstract": True}


def test_keyword_search_can_disable_default_abstract_filter(monkeypatch):
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    assert search.crossref_keyword_search("cancer", has_abstract=False) == []
    assert fetch.call_args.kwargs["filters"] == {}


def test_cancer_journal_preset_is_named_and_exported():
    assert crossref.CANCER_JOURNAL_ISSNS is search.CANCER_JOURNAL_ISSNS
    assert search.CANCER_JOURNAL_ISSNS == {
        "Cancer Research": {"print": "0008-5472", "online": "1538-7445"},
        "Molecular Cancer Therapeutics": {"print": "1535-7163", "online": "1538-8514"},
        "Clinical Cancer Research": {"print": "1078-0432", "online": "1557-3265"},
        "Journal of Clinical Oncology": {"print": "0732-183X", "online": "1527-7755"},
        "Annals of Oncology": {"print": "0923-7534", "online": "1569-8041"},
        "Cancer Immunology Research": {"print": "2326-6066", "online": "2326-6074"},
        "Blood": {"print": "0006-4971", "online": "1528-0020"},
        "HemaSphere": {"online": "2572-9241"},
        "Hematological Oncology": {"print": "0278-0232", "online": "1099-1069"},
        "Journal for ImmunoTherapy of Cancer": {"online": "2051-1426"},
        "Neuro-Oncology": {"print": "1522-8517", "online": "1523-5866"},
        "International Journal of Radiation Oncology, Biology, Physics": {
            "print": "0360-3016",
            "online": "1879-355X",
        },
    }


def test_cancer_preset_sends_repeated_issn_filters_and_abstract_requirement():
    session = Mock()
    session.get.return_value = response()
    assert search.crossref_keyword_search("BB102", cancer_journals_only=True, session=session) == []
    sent = session.get.call_args.kwargs["params"]["filter"].split(",")
    assert "has-abstract:true" in sent
    expected = {
        f"issn:{issn}"
        for journal in search.CANCER_JOURNAL_ISSNS.values()
        for issn in journal.values()
    }
    assert set(sent) == expected | {"has-abstract:true"}
    assert len(sent) == 23


def test_journal_filter_lists_are_repeated_and_deduplicated():
    session = Mock()
    session.get.return_value = response()
    filters = {"issn": ["0008-5472", "1078-0432", "0008-5472"], "has-abstract": True}
    search.search_req("BB102", filters=filters, session=session)
    assert (
        session.get.call_args.kwargs["params"]["filter"]
        == "has-abstract:true,issn:0008-5472,issn:1078-0432"
    )
    assert filters["issn"] == ["0008-5472", "1078-0432", "0008-5472"]


@pytest.mark.parametrize("value", [[], [""], [None]])
def test_invalid_filter_lists_rejected_before_http(value):
    session = Mock()
    with pytest.raises(ValueError, match="Filter lists"):
        search.search_req("cancer", filters={"issn": value}, session=session)
    session.get.assert_not_called()


def test_cancer_preset_preserves_caller_filters(monkeypatch):
    filters = {"type": "journal-article"}
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    search.crossref_keyword_search(
        "cancer", cancer_journals_only=True, filters=filters, has_abstract=False
    )
    assert filters == {"type": "journal-article"}
    sent = fetch.call_args.kwargs["filters"]
    assert sent["type"] == "journal-article"
    assert "issn" in sent and "has-abstract" not in sent


@pytest.mark.parametrize("issns", ["0008-5472", ["0008-5472", "1078-0432"]])
def test_cancer_preset_retains_narrower_journal_selection(monkeypatch, issns):
    fetch = Mock(return_value=([], 0, None))
    monkeypatch.setattr(search, "search_req", fetch)
    search.crossref_keyword_search("cancer", cancer_journals_only=True, filters={"issn": issns})
    assert fetch.call_args.kwargs["filters"]["issn"] == issns


def test_cancer_preset_rejects_outside_issn():
    with pytest.raises(ValueError, match="conflicts"):
        search.crossref_keyword_search(
            "cancer", cancer_journals_only=True, filters={"issn": ["0008-5472", "0000-0000"]}
        )


def test_keyword_search_title_only_is_forwarded():
    session = Mock()
    session.get.return_value = response()
    assert search.crossref_keyword_search("BB102", query_field="query.title", session=session) == []
    params = session.get.call_args.kwargs["params"]
    assert params["query.title"] == "BB102"
    assert "query" not in params and "query.bibliographic" not in params
    assert params["filter"] == "has-abstract:true"


def test_keyword_search_rejects_bibliographic_query():
    session = Mock()
    with pytest.raises(ValueError, match="query field"):
        search.crossref_keyword_search("BB102", query_field="query.bibliographic", session=session)
    session.get.assert_not_called()
