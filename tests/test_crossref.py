# ruff: noqa: S106 -- deliberately fake credentials in authentication tests
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from document_tools.clients import _crossref_http as crossref_http
from document_tools.clients import crossref
from document_tools.clients import crossref_abstracts as abstracts
from document_tools.db import crossref as crossref_db
from document_tools.parsers.crossref import parse_work


@pytest.fixture
def work():
    return {
        "DOI": "10.1000/ABC",
        "title": ["Example abstract"],
        "container-title": ["Journal"],
        "published": {"date-parts": [[2026, 10, 13]]},
        "type": "journal-article",
        "abstract": "<jats:p>Abstract with <jats:italic>markup</jats:italic>.</jats:p>",
    }


def conn(rows=()):
    result = Mock()
    result.execute.return_value.fetchall.return_value = list(rows)
    return result


def response(work, status=200):
    result = Mock()
    result.status_code = status
    result.json.return_value = {"status": "ok", "message-type": "work", "message": work}
    return result


def test_get_work_quotes_doi_and_uses_cache_options(work):
    session = Mock()
    session.get.return_value = response(work)
    assert (
        crossref.get_work(
            "https://doi.org/10.1000/ABC",
            session=session,
            mailto="test@example.org",
            force_refresh=True,
        )
        == work
    )
    args, kwargs = session.get.call_args
    assert args[0] == "https://api.crossref.org/works/10.1000%2Fabc"
    assert kwargs["params"] == {"mailto": "test@example.org"}
    assert kwargs["force_refresh"] is True
    assert kwargs["expire_after"] == 604800
    assert kwargs["timeout"] == 30


def test_get_work_missing():
    session = Mock()
    session.get.return_value = response(None, 404)
    assert crossref.get_work("10.1000/abc", session=session) is None
    session.get.return_value.json.assert_not_called()


def test_get_work_http_errors_propagate(work):
    session = Mock()
    session.get.return_value = response(work, 429)
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("429")
    with pytest.raises(requests.HTTPError):
        crossref.get_work("10.1000/abc", session=session)


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "error", "message-type": "work"},
        {"status": "ok", "message-type": "work-list"},
        {"status": "ok", "message-type": "work", "message": {"DOI": "10.1000/wrong"}},
        {"status": "ok", "message-type": "work", "message": {}},
    ],
)
def test_get_work_invalid_responses(payload):
    session = Mock()
    session.get.return_value = response(None)
    session.get.return_value.json.return_value = payload
    with pytest.raises(ValueError):
        crossref.get_work("10.1000/abc", session=session)



def test_parse_work_preserves_original_xml_and_metadata(work):
    row = parse_work(work)
    assert row["doi"] == "10.1000/abc"
    assert row["xml"] == work["abstract"]
    assert json.loads(row["json_data"]) == work
    assert row["title"] == "Example abstract"
    assert row["journal"] == "Journal"
    assert row["pubdate"] == "2026-10-13"
    assert row["pubtype"] == "journal-article"
    assert row["text"] is None and row["md"] is None


@pytest.mark.parametrize("abstract", [None, "", "  "])
def test_parse_work_missing_abstract(work, abstract):
    work["abstract"] = abstract
    assert parse_work(work)["xml"] is None


def test_parse_work_invalid_abstract(work):
    work["abstract"] = {"text": "bad"}
    with pytest.raises(ValueError, match="JATS XML string"):
        parse_work(work)


@pytest.mark.parametrize(("date", "expected"), [([2026], "2026"), ([2026, 2], "2026-02")])
def test_parse_work_partial_date_and_optional_metadata(date, expected):
    row = parse_work({"DOI": "10.1000/abc", "issued": {"date-parts": [date]}})
    assert row["pubdate"] == expected
    assert row["title"] is None
    assert row["journal"] is None
    assert row["xml"] is None


def test_create_table_and_migration_match():
    from pathlib import Path

    connection = conn()
    abstracts.create_db_table(connection)
    sql = connection.execute.call_args.args[0]
    assert "doi TEXT NOT NULL UNIQUE" in sql
    assert "xml TEXT," in sql
    assert "json_data TEXT NOT NULL" in sql
    migration = Path("migrations/0003_add_crossref_abstracts.sql").read_text()
    assert migration.strip().rstrip(";") == sql.strip()


def test_get_from_db_normalizes_chunks_and_orders():
    connection = conn()
    connection.execute.return_value.fetchall.side_effect = [
        [{"doi": "10.1000/b"}, {"doi": "10.1000/a"}],
        [{"doi": "10.1000/c"}],
    ]
    result = abstracts.get_abstracts_from_db(
        connection, ["10.1000/A", "10.1000/b", "10.1000/c"], chunk_size=2
    )
    assert [row["doi"] for row in result] == ["10.1000/a", "10.1000/b", "10.1000/c"]
    assert connection.execute.call_args_list[0].args[1] == ["10.1000/a", "10.1000/b"]
    assert connection.execute.call_args_list[1].args[1] == ["10.1000/c"]


def test_get_from_db_empty_does_not_query():
    connection = conn()
    assert abstracts.get_abstracts_from_db(connection, []) == []
    connection.execute.assert_not_called()


def test_get_from_db_rejects_bad_chunk_size():
    with pytest.raises(ValueError):
        abstracts.get_abstracts_from_db(conn(), [], chunk_size=0)


@pytest.mark.parametrize("as_dataframe", [False, True])
def test_upsert_normalizes_dois_and_discards_db_only_columns(monkeypatch, work, as_dataframe):
    row = parse_work(work)
    documents = [row | {"id": 7, "last_updated_at": "now"}]
    if as_dataframe:
        documents = pd.DataFrame(documents)
    save = Mock(return_value=1)
    monkeypatch.setattr(crossref_db, "append_df_to_sql", save)
    assert abstracts.add_abstracts_to_db(conn(), documents) == 1
    df = save.call_args.args[0]
    assert list(df.columns) == abstracts.TABLE_INPUT_COLS
    assert df.iloc[0]["doi"] == "10.1000/abc"
    assert save.call_args.kwargs["conflict_columns"] == ["doi"]


def test_load_fresh_records_without_abstract_skips_api(monkeypatch):
    connection = conn([{"doi": "10.1000/abc", "xml": None, "last_updated_at": datetime.now(UTC)}])
    fetch = Mock()
    monkeypatch.setattr(abstracts, "fetch_works_from_api", fetch)
    abstracts.load_abstracts_from_api(connection, ["10.1000/ABC"])
    fetch.assert_not_called()


@pytest.mark.parametrize("force_refresh", [False, True])
def test_load_stale_records_refreshes_and_stores(monkeypatch, work, force_refresh):
    connection = conn(
        [{"doi": "10.1000/abc", "last_updated_at": datetime.now(UTC) - timedelta(days=8)}]
    )
    fetch = Mock(return_value={"10.1000/abc": work})
    save = Mock()
    monkeypatch.setattr(abstracts, "fetch_works_from_api", fetch)
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    abstracts.load_abstracts_from_api(connection, ["10.1000/ABC"], force_refresh=force_refresh)
    assert fetch.call_args.kwargs["force_refresh"] is True
    assert save.call_args.args[1][0]["xml"] == work["abstract"]


def test_load_missing_work_does_not_store_placeholder(monkeypatch):
    monkeypatch.setattr(abstracts, "fetch_works_from_api", Mock(return_value={}))
    save = Mock()
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    abstracts.load_abstracts_from_api(conn(), ["10.1000/abc"])
    save.assert_not_called()


def test_load_work_without_abstract_is_stored(monkeypatch, work):
    work.pop("abstract")
    monkeypatch.setattr(abstracts, "fetch_works_from_api", Mock(return_value={"10.1000/abc": work}))
    save = Mock()
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    abstracts.load_abstracts_from_api(conn(), ["10.1000/abc"])
    assert save.call_args.args[1][0]["xml"] is None


def test_populate_formats_uses_crossref_source_and_preserves_xml(monkeypatch, work):
    row = parse_work(work)
    convert = Mock(side_effect=["Plain abstract", "Markdown abstract"])
    save = Mock()
    monkeypatch.setattr(abstracts, "convert_format", convert)
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    rows = abstracts._populate_formats(conn(), [row])
    assert rows[0]["xml"] == work["abstract"]
    assert rows[0]["text"] == "Plain abstract"
    assert rows[0]["md"] == "Markdown abstract"
    assert convert.call_args_list[0].args == ("xml", "txt", work["abstract"])
    assert all(call.kwargs["source_type"] == "crossref" for call in convert.call_args_list)
    save.assert_called_once()


def test_populate_formats_skips_present_formats_and_missing_xml(monkeypatch, work):
    row = parse_work(work) | {"text": "existing", "md": "existing"}
    convert = Mock()
    save = Mock()
    monkeypatch.setattr(abstracts, "convert_format", convert)
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    abstracts._populate_formats(conn(), [row, row | {"xml": None, "text": None, "md": None}])
    convert.assert_not_called()
    save.assert_not_called()


def test_get_abstracts_source_columns_and_no_pmid_lookup(monkeypatch, work):
    row = parse_work(work) | {"id": 1, "last_updated_at": "now", "text": "Text", "md": "MD"}
    connection = conn()
    load = Mock()
    monkeypatch.setattr(abstracts, "load_abstracts_from_api", load)
    monkeypatch.setattr(abstracts, "get_abstracts_from_db", lambda *args: [row])
    result = abstracts.get_abstracts(["10.1000/ABC"], connection)
    assert result.iloc[0]["source"] == "crossref"
    assert result.iloc[0]["pmid"] is None
    assert result.iloc[0]["text"] == "Text"
    assert list(result.columns) == abstracts.RESULT_COLS
    connection.close.assert_not_called()


@pytest.mark.parametrize("strict", [False, True])
def test_get_abstracts_without_abstract(monkeypatch, work, strict):
    row = parse_work(work) | {"xml": None}
    monkeypatch.setattr(abstracts, "load_abstracts_from_api", Mock())
    monkeypatch.setattr(abstracts, "get_abstracts_from_db", lambda *args: [row])
    if strict:
        with pytest.raises(ValueError, match="unavailable"):
            abstracts.get_abstracts(["10.1000/abc"], conn(), strict=True)
    else:
        result = abstracts.get_abstracts(["10.1000/abc"], conn())
        assert result.empty
        assert list(result.columns) == abstracts.RESULT_COLS


def test_get_abstracts_closes_owned_connection_on_failure(monkeypatch):
    connection = conn()
    monkeypatch.setattr(abstracts, "connect", lambda: connection)
    monkeypatch.setattr(
        abstracts, "load_abstracts_from_api", Mock(side_effect=RuntimeError("API failed"))
    )
    with pytest.raises(RuntimeError):
        abstracts.get_abstracts(["10.1000/abc"])
    connection.close.assert_called_once_with()


def test_get_abstracts_empty_never_connects(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(abstracts, "connect", connect)
    result = abstracts.get_abstracts([])
    assert result.empty
    assert list(result.columns) == abstracts.RESULT_COLS
    connect.assert_not_called()


def test_get_work_uses_separate_default_session(monkeypatch, work):
    session = Mock()
    session.get.return_value = response(work)
    factory = Mock(return_value=session)
    monkeypatch.setattr(crossref, "_default_session", factory)
    assert crossref.get_work("10.1000/abc") == work
    factory.assert_called_once_with()
    assert "api-key" not in session.get.call_args.kwargs["headers"]


def test_force_refresh_fetches_fresh_records(monkeypatch, work):
    connection = conn([{"doi": "10.1000/abc", "last_updated_at": datetime.now(UTC)}])
    fetch = Mock(return_value={"10.1000/abc": work})
    monkeypatch.setattr(abstracts, "fetch_works_from_api", fetch)
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", Mock())
    abstracts.load_abstracts_from_api(connection, ["10.1000/abc"], force_refresh=True)
    assert fetch.call_args.kwargs["force_refresh"] is True


def test_conversion_failure_does_not_save_partial_formats(monkeypatch, work):
    monkeypatch.setattr(
        abstracts, "convert_format", Mock(side_effect=["Text", ValueError("invalid JATS")])
    )
    save = Mock()
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    with pytest.raises(ValueError, match="invalid JATS"):
        abstracts._populate_formats(conn(), [parse_work(work)])
    save.assert_not_called()


def test_load_api_failure_does_not_save(monkeypatch):
    monkeypatch.setattr(
        abstracts, "fetch_works_from_api", Mock(side_effect=requests.HTTPError("503"))
    )
    save = Mock()
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    with pytest.raises(requests.HTTPError):
        abstracts.load_abstracts_from_api(conn(), ["10.1000/abc"])
    save.assert_not_called()


def test_get_work_configured_token_and_mailto(monkeypatch, work):
    from document_tools.config import CrossrefConfig

    monkeypatch.setattr(
        crossref_http,
        "CROSSREF_CONFIG",
        CrossrefConfig(api_token="configured-token", mailto="configured@example.org"),
    )
    session = Mock()
    session.get.return_value = response(work)
    crossref.get_work("10.1000/abc", session=session)
    kwargs = session.get.call_args.kwargs
    assert kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer configured-token"
    assert kwargs["params"] == {"mailto": "configured@example.org"}
    assert "configured-token" not in session.get.call_args.args[0]
    assert "configured-token" not in str(kwargs["params"])


def test_get_work_explicit_credentials_override_configuration(monkeypatch, work):
    from document_tools.config import CrossrefConfig

    monkeypatch.setattr(
        crossref_http,
        "CROSSREF_CONFIG",
        CrossrefConfig(api_token="configured-token", mailto="configured@example.org"),
    )
    session = Mock()
    session.get.return_value = response(work)
    crossref.get_work(
        "10.1000/abc", session=session, api_token="override-token", mailto="override@example.org"
    )
    kwargs = session.get.call_args.kwargs
    assert kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer override-token"
    assert kwargs["params"] == {"mailto": "override@example.org"}
    crossref.get_work("10.1000/abc", session=session, api_token="", mailto="")
    kwargs = session.get.call_args.kwargs
    assert "Crossref-Plus-API-Token" not in kwargs["headers"]
    assert kwargs["params"] == {}


def test_get_work_authentication_error_propagates(work):
    session = Mock()
    session.get.return_value = response(work, 401)
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("401")
    with pytest.raises(requests.HTTPError):
        crossref.get_work("10.1000/abc", session=session, api_token="invalid-token")
    assert session.get.call_count == 1


def test_get_work_rejects_token_newlines():
    session = Mock()
    with pytest.raises(ValueError, match="newlines"):
        crossref.get_work("10.1000/abc", session=session, api_token="first\nsecond")
    session.get.assert_not_called()


def test_abstract_api_forwards_token_through_all_layers(monkeypatch, work):
    session = Mock()
    session.get.return_value = response(work)
    row = parse_work(work) | {"text": "Text", "md": "MD", "id": 1, "last_updated_at": "now"}
    connection = conn()
    # First read finds no cached work; second read sees the persisted API result.
    connection.execute.return_value.fetchall.side_effect = [[], [row]]
    save = Mock()
    monkeypatch.setattr(abstracts, "add_abstracts_to_db", save)
    result = abstracts.get_abstracts(
        ["10.1000/abc"], connection, session=session, api_token="call-token"
    )
    assert result.iloc[0]["doi"] == "10.1000/abc"
    assert session.get.call_args.kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer call-token"
    save.assert_called_once()


def test_default_session_redacts_token_header(monkeypatch):
    from types import ModuleType

    cache_module = ModuleType("document_tools.cache")
    factory = Mock()
    cache_module.setup_cached_session = factory
    monkeypatch.setattr(crossref_http, "setup_cached_session", factory)
    crossref._default_session.cache_clear()
    try:
        assert crossref._default_session() is factory.return_value
        assert "Crossref-Plus-API-Token" in factory.call_args.kwargs["ignored_parameters"]
    finally:
        crossref._default_session.cache_clear()


def test_default_session_uses_shared_factory_with_crossref_settings(monkeypatch):
    from types import ModuleType

    cache_module = ModuleType("document_tools.cache")
    factory = Mock()
    cache_module.setup_cached_session = factory
    monkeypatch.setattr(crossref_http, "setup_cached_session", factory)
    crossref._default_session.cache_clear()
    try:
        assert crossref._default_session() is factory.return_value
        kwargs = factory.call_args.kwargs
        assert kwargs["per_second"] == 5
        assert kwargs["allowable_codes"] == (200, 404)
        assert kwargs["expire_after"] == 604800
        assert "Crossref-Plus-API-Token" in kwargs["ignored_parameters"]
        assert "mailto" in kwargs["ignored_parameters"]
        # Reuse one adapter/limiter across calls using the default session.
        crossref._default_session()
        factory.assert_called_once()
    finally:
        crossref._default_session.cache_clear()


def test_cache_work_records_preserves_unchanged_derived_formats(monkeypatch, work):
    existing = parse_work(work) | {"text": "cached text", "md": "cached markdown"}
    monkeypatch.setattr(crossref_db, "get_abstracts_from_db", Mock(return_value=[existing]))
    save = Mock()
    monkeypatch.setattr(crossref_db, "add_abstracts_to_db", save)
    abstracts.cache_work_records(conn(), [work])
    saved = save.call_args.args[1][0]
    assert saved["text"] == "cached text"
    assert saved["md"] == "cached markdown"
    assert saved["xml"] == work["abstract"]


def test_cache_work_records_invalidates_changed_xml(monkeypatch, work):
    existing = parse_work(work) | {"text": "old text", "md": "old markdown"}
    monkeypatch.setattr(crossref_db, "get_abstracts_from_db", Mock(return_value=[existing]))
    save = Mock()
    monkeypatch.setattr(crossref_db, "add_abstracts_to_db", save)
    changed = work | {"abstract": "<jats:p>Changed abstract.</jats:p>"}
    abstracts.cache_work_records(conn(), [changed])
    saved = save.call_args.args[1][0]
    assert saved["text"] is None and saved["md"] is None
    assert saved["xml"] == changed["abstract"]


def test_cache_work_records_empty_never_queries():
    connection = conn()
    abstracts.cache_work_records(connection, [])
    connection.execute.assert_not_called()


@pytest.mark.parametrize("cached", [False, True])
def test_work_request_logged_only_when_not_cached(work, caplog, cached):
    import logging

    session = Mock()
    reply = response(work)
    reply.from_cache = cached
    reply.url = "https://api.crossref.org/works/10.1000%2Fabc"
    session.get.return_value = reply
    with caplog.at_level(logging.INFO):
        crossref.get_work("10.1000/abc", session=session)
    assert (f"GET {reply.url}" in caplog.text) is (not cached)
