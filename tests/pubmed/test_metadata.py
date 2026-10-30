from __future__ import annotations

from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from document_tools.clients import pubmed_metadata


def _metadata_row(
    *,
    uid: str = "123",
    pmid: str = "123",
    pmcid: str = "PMC123",
    doi: str = "10.1000/test",
    source: str = "Test Journal",
    title: str = "Test Article",
    pubdate: str = "2025",
    pubtype: list[str] | None = None,
) -> dict:
    if pubtype is None:
        pubtype = ["Journal Article"]

    articleids = []

    if pmid:
        articleids.append({"idtype": "pubmed", "value": pmid})

    if pmcid:
        articleids.append({"idtype": "pmc", "value": pmcid})

    if doi:
        articleids.append({"idtype": "doi", "value": doi})

    return {
        "uid": uid,
        "articleids": articleids,
        "pubtype": pubtype,
        "source": source,
        "title": title,
        "pubdate": pubdate,
    }


class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchall(self):
        return self.rows


class _RecordingConnection:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []
        self.closed = False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return _Result(self.rows)

    def close(self):
        self.closed = True


def test_create_db_table_creates_table_and_pmcid_index():
    conn = _RecordingConnection()

    pubmed_metadata.create_db_table(conn)

    statements = [sql for sql, _ in conn.calls]
    create_sql = statements[0]
    for definition in (
        "pmid TEXT NOT NULL UNIQUE",
        "pmcid TEXT",
        "doi TEXT",
        "journal TEXT",
        "pubdate TEXT",
        "epubdate TEXT",
        "pubdate_search DATE",
        "pubtype TEXT",
        "title TEXT",
    ):
        assert definition in create_sql

    assert "ALTER TABLE article_metadata ADD COLUMN IF NOT EXISTS epubdate TEXT" in statements
    assert "ALTER TABLE article_metadata ADD COLUMN IF NOT EXISTS pubdate_search DATE" in statements
    assert (
        "CREATE INDEX IF NOT EXISTS idx_article_metadata_pmcid ON article_metadata(pmcid)"
        in statements
    )
    assert (
        "CREATE INDEX IF NOT EXISTS idx_article_metadata_doi ON article_metadata(doi)" in statements
    )


def test_get_metadata_from_db_without_ids_returns_all_rows():
    rows = [{"pmid": "1", "pmcid": "PMC1"}, {"pmid": "2", "pmcid": "PMC2"}]

    conn = _RecordingConnection(rows)

    result = pubmed_metadata.get_metadata_from_db(conn)

    assert result == rows
    assert conn.calls == [(f"SELECT * FROM {pubmed_metadata.TABLE_NAME}", None)]


def test_get_metadata_from_db_chunks_and_searches_pmid_and_pmcid():
    conn = _RecordingConnection([])

    pubmed_metadata.get_metadata_from_db(conn, ["1", "PMC2", "3"], chunk_size=2)

    assert len(conn.calls) == 2

    sql1, params1 = conn.calls[0]
    sql2, params2 = conn.calls[1]

    assert "pmcid IN (%s, %s) OR pmid IN (%s, %s)" in sql1
    assert params1 == ["1", "PMC2", "1", "PMC2"]

    assert "pmcid IN (%s) OR pmid IN (%s)" in sql2
    assert params2 == ["3", "3"]


@pytest.mark.parametrize("as_dataframe", [False, True])
def test_add_metadata_to_db_uses_expected_upsert(monkeypatch, as_dataframe):
    record = {
        "pmid": "123",
        "doi": "10.1000/test",
        "journal": "Journal",
        "pmcid": "PMC123",
        "pubdate": "2025",
        "pubtype": "Journal Article",
        "title": "Title",
    }

    captured = {}

    def fake_append_df_to_sql(df, table, conn, conflict_columns, update_columns):
        captured["df"] = df.copy()
        captured["table"] = table
        captured["conn"] = conn
        captured["conflict_columns"] = conflict_columns
        captured["update_columns"] = update_columns
        return 1

    monkeypatch.setattr(pubmed_metadata, "append_df_to_sql", fake_append_df_to_sql)

    documents = pd.DataFrame.from_records([record]) if as_dataframe else [record]

    conn = object()

    result = pubmed_metadata.add_metadata_to_db(conn, documents)

    assert result == 1
    assert captured["table"] == pubmed_metadata.TABLE_NAME
    assert captured["conn"] is conn

    assert captured["conflict_columns"] == ["pmid"]

    assert captured["update_columns"] == [
        "doi",
        "journal",
        "pmcid",
        "pubdate",
        "epubdate",
        "pubdate_search",
        "pubtype",
        "title",
    ]

    assert captured["df"].iloc[0]["pmid"] == "123"


def test_get_pubmed_metadata_routes_pubmed_and_pmc_ids(monkeypatch, caplog):
    calls = []

    def fake_get(ids, *, database, **kwargs):
        calls.append((ids, database, kwargs))
        return [{"uid": ids[0], "database": database}] if ids else []

    monkeypatch.setattr(pubmed_metadata, "_get_pubmed_metadata", fake_get)

    result = pubmed_metadata.get_pubmed_metadata(["123", "PMC456", "not-an-id"], quiet=True)

    assert calls == [(["123"], "pubmed", {"quiet": True}), (["456"], "pmc", {"quiet": True})]

    assert len(result) == 2

    assert "Will not search for metadata" in caplog.text
    assert "not-an-id" in caplog.text


def test_get_pubmed_metadata_deduplicates_ids(monkeypatch):
    calls = []

    def fake_get(ids, *, database, **kwargs):
        calls.append((set(ids), database))
        return []

    monkeypatch.setattr(pubmed_metadata, "_get_pubmed_metadata", fake_get)

    pubmed_metadata.get_pubmed_metadata(["123", "123", "PMC456", "PMC456"])

    assert calls == [({"123"}, "pubmed"), ({"456"}, "pmc")]


def test_normalize_pubmed_metadata_empty_input():
    result = pubmed_metadata._normalize_pubmed_metadata([])

    assert list(result.columns) == pubmed_metadata.TABLE_INPUT_COLS
    assert result.empty


def test_normalize_pubmed_metadata_basic_record():
    result = pubmed_metadata._normalize_pubmed_metadata([_metadata_row()])

    assert len(result) == 1

    row = result.iloc[0]

    assert row["pmid"] == "123"
    assert row["pmcid"] == "PMC123"
    assert row["doi"] == "10.1000/test"
    assert row["journal"] == "Test Journal"
    assert row["title"] == "Test Article"
    assert row["pubdate"] == "2025"
    assert row["pubtype"] == "Journal Article"


def test_normalize_pubmed_metadata_joins_multiple_pubtypes():
    result = pubmed_metadata._normalize_pubmed_metadata(
        [_metadata_row(pubtype=["Journal Article", "Review"])]
    )

    assert result.iloc[0]["pubtype"] == "Journal Article;Review"


def test_normalize_pubmed_metadata_handles_missing_optional_ids():
    result = pubmed_metadata._normalize_pubmed_metadata([_metadata_row(pmcid="", doi="")])

    assert result.iloc[0]["pmid"] == "123"
    assert result.iloc[0]["pmcid"] == ""
    assert result.iloc[0]["doi"] == ""


def test_normalize_pubmed_metadata_accepts_pmc_style_id_names():
    record = _metadata_row()

    for article_id in record["articleids"]:
        if article_id["idtype"] == "pubmed":
            article_id["idtype"] = "pmid"
        elif article_id["idtype"] == "pmc":
            article_id["idtype"] = "pmcid"

    result = pubmed_metadata._normalize_pubmed_metadata([record])

    assert result.iloc[0]["pmid"] == "123"
    assert result.iloc[0]["pmcid"] == "PMC123"


def test_normalize_pubmed_metadata_no_articleids_non_strict():
    record = _metadata_row()
    record["articleids"] = []

    result = pubmed_metadata._normalize_pubmed_metadata([record], strict=False)

    assert result.empty
    assert list(result.columns) == pubmed_metadata.TABLE_INPUT_COLS


def test_normalize_pubmed_metadata_no_articleids_strict():
    record = _metadata_row()
    record["articleids"] = []

    with pytest.raises(ValueError, match="failed to find metadata"):
        pubmed_metadata._normalize_pubmed_metadata([record], strict=True)


def test_get_pubmed_metadata_filters_document_summary_error(monkeypatch, caplog):
    response = Mock()
    response.from_cache = True
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "result": {"uids": ["123"], "123": {"uid": "123", "error": "cannot get document summary"}}
    }

    session = Mock()
    session.get.return_value = response

    result = pubmed_metadata._get_pubmed_metadata(["123"], session=session)

    assert result == []
    assert "404 error retrieving metadata" in caplog.text


def test_get_pubmed_metadata_filters_other_article_error(caplog):
    response = Mock()
    response.from_cache = True
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "result": {"uids": ["123"], "123": {"uid": "123", "error": "some other error"}}
    }

    session = Mock()
    session.get.return_value = response

    result = pubmed_metadata._get_pubmed_metadata(["123"], session=session)

    assert result == []
    assert "error retrieving metadata" in caplog.text


def test_get_pubmed_metadata_raises_when_result_missing():
    response = Mock()
    response.from_cache = True
    response.raise_for_status.return_value = None
    response.json.return_value = {"unexpected": "value"}

    session = Mock()
    session.get.return_value = response

    with pytest.raises(AssertionError, match='response body has no field "result"'):
        pubmed_metadata._get_pubmed_metadata(["123"], session=session)


def test_get_pubmed_metadata_retries_missing_records_with_force_refresh(monkeypatch):
    calls = []

    initial = Mock()
    initial.from_cache = True
    initial.raise_for_status.return_value = None
    initial.json.return_value = {"result": {"uids": ["1"], "1": {"uid": "1", "articleids": []}}}

    session = Mock()
    session.get.return_value = initial

    def fake_recursive(
        ids,
        raise_on_error=True,
        max_chunk_size=50,
        database="pubmed",
        retry=3,
        force_refresh=False,
        quiet=False,
        session=None,
    ):
        calls.append(
            {
                "ids": ids,
                "max_chunk_size": max_chunk_size,
                "database": database,
                "retry": retry,
                "force_refresh": force_refresh,
                "quiet": quiet,
            }
        )

        return []

    original = pubmed_metadata._get_pubmed_metadata

    # Patch only recursive invocations after the first request.
    call_count = 0

    def wrapper(*args, **kwargs):
        nonlocal call_count
        call_count += 1

        if call_count == 1:
            return original(*args, **kwargs)

        return fake_recursive(*args, **kwargs)

    monkeypatch.setattr(pubmed_metadata, "_get_pubmed_metadata", wrapper)

    with pytest.raises(AssertionError, match="number of records retrieved"):
        wrapper(["1", "2"], session=session)

    assert calls

    retry_call = calls[0]

    assert retry_call["ids"] == ["1", "2"]
    assert retry_call["max_chunk_size"] == 1
    assert retry_call["force_refresh"] is True
    assert retry_call["quiet"] is True


def test_get_pubmed_metadata_missing_records_non_strict_warns(caplog):
    response = Mock()
    response.from_cache = True
    response.raise_for_status.return_value = None
    response.json.return_value = {"result": {"uids": ["1"], "1": {"uid": "1"}}}

    session = Mock()
    session.get.return_value = response

    result = pubmed_metadata._get_pubmed_metadata(
        ["1", "2"], raise_on_error=False, force_refresh=True, session=session
    )

    assert result == [{"uid": "1"}]

    assert "number of records retrieved" in caplog.text
    assert "Failed to fetch" in caplog.text


def test_get_pubmed_metadata_http_500_retries_in_smaller_chunks(monkeypatch):
    response = Mock()
    response.from_cache = True

    error_response = Mock()
    error_response.status_code = 500

    error = requests.exceptions.HTTPError(response=error_response)

    response.raise_for_status.side_effect = error

    session = Mock()
    session.get.return_value = response

    recursive_calls = []

    original = pubmed_metadata._get_pubmed_metadata
    invocation_count = 0

    def wrapper(*args, **kwargs):
        nonlocal invocation_count
        invocation_count += 1

        if invocation_count == 1:
            return original(*args, **kwargs)

        recursive_calls.append({"args": args, "kwargs": kwargs})
        return []

    monkeypatch.setattr(pubmed_metadata, "_get_pubmed_metadata", wrapper)

    result = wrapper(["1", "2", "3"], max_chunk_size=3, session=session)

    assert result == []

    assert len(recursive_calls) == 1

    args = recursive_calls[0]["args"]
    kwargs = recursive_calls[0]["kwargs"]

    assert args[0] == ["1", "2", "3"]
    assert kwargs["max_chunk_size"] == 1
    assert kwargs["quiet"] is True


def test_load_metadata_from_api_returns_immediately_for_empty_ids():
    conn = Mock()

    pubmed_metadata.load_metadata_from_api(conn, [])

    conn.execute.assert_not_called()


def test_load_metadata_from_api_skips_existing_ids(monkeypatch):
    conn = Mock()

    conn.execute.return_value.fetchall.return_value = [{"pmid": "123", "pmcid": "PMC123"}]

    fetch = Mock()

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", fetch)

    pubmed_metadata.load_metadata_from_api(conn, ["123", "PMC123"])

    fetch.assert_not_called()


def test_load_metadata_from_api_fetches_and_stores_missing_ids(monkeypatch):
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []

    raw = [_metadata_row()]

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", lambda ids, raise_on_error: raw)

    written = []

    monkeypatch.setattr(
        pubmed_metadata, "add_metadata_to_db", lambda db_conn, df: written.append(df.copy())
    )

    pubmed_metadata.load_metadata_from_api(conn, ["123"])

    assert len(written) == 1

    df = written[0]

    assert df.iloc[0]["pmid"] == "123"
    assert df.iloc[0]["pmcid"] == "PMC123"
    assert df.iloc[0]["doi"] == "10.1000/test"


def test_load_metadata_from_api_strict_raises_when_nothing_found(monkeypatch):
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", lambda ids, raise_on_error: [])

    with pytest.raises(ValueError, match="unable to fetch metadata"):
        pubmed_metadata.load_metadata_from_api(conn, ["123"], strict=True)


def test_load_metadata_from_api_non_strict_warns_on_missing(monkeypatch, caplog):
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", lambda ids, raise_on_error: [])

    monkeypatch.setattr(pubmed_metadata, "add_metadata_to_db", lambda conn, df: None)

    pubmed_metadata.load_metadata_from_api(conn, ["123"], strict=False)

    assert "failed to fetch 1 articles" in caplog.text


def test_load_metadata_from_api_uses_pmcid_when_pmid_missing(monkeypatch):
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []

    normalized = pd.DataFrame.from_records(
        [
            {
                "pmid": "",
                "pmcid": "PMC123",
                "doi": "",
                "journal": "Journal",
                "pubdate": "2025",
                "pubtype": "Book",
                "title": "Title",
            }
        ]
    )

    monkeypatch.setattr(pubmed_metadata, "get_pubmed_metadata", lambda ids, raise_on_error: [{}])

    monkeypatch.setattr(
        pubmed_metadata, "_normalize_pubmed_metadata", lambda data, strict: normalized.copy()
    )

    written = []

    monkeypatch.setattr(
        pubmed_metadata, "add_metadata_to_db", lambda db_conn, df: written.append(df.copy())
    )

    pubmed_metadata.load_metadata_from_api(conn, ["PMC123"])

    assert written[0].iloc[0]["pmid"] == "PMC123"


def test_get_metadata_uses_supplied_connection(monkeypatch):
    conn = Mock()

    load = Mock()
    monkeypatch.setattr(pubmed_metadata, "load_metadata_from_api", load)

    monkeypatch.setattr(
        pubmed_metadata, "get_metadata_from_db", lambda db_conn, ids: [{"pmid": "123"}]
    )

    result = pubmed_metadata.get_metadata(["123"], conn=conn, strict=True)

    assert result == [{"pmid": "123"}]

    load.assert_called_once_with(conn, ["123"], strict=True)

    conn.close.assert_not_called()


def test_get_metadata_manages_connection_when_none_supplied(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(pubmed_metadata, "connect", lambda: conn)
    create = Mock()

    monkeypatch.setattr(pubmed_metadata, "create_db_table", create)

    monkeypatch.setattr(
        pubmed_metadata, "load_metadata_from_api", lambda db_conn, ids, strict=False: None
    )

    monkeypatch.setattr(pubmed_metadata, "get_metadata_from_db", lambda db_conn, ids: [])

    result = pubmed_metadata.get_metadata(["123"])

    assert result == []

    create.assert_called_once_with(conn)
    conn.close.assert_called_once_with()


@pytest.mark.parametrize("as_dataframe", [False, True])
def test_metadata_writes_normalize_dois_without_mutating_input(monkeypatch, as_dataframe):
    rows = [
        {
            "pmid": "1",
            "doi": " DOI: 10.1000/ABC ",
            "journal": "J",
            "pmcid": "",
            "pubdate": "2026",
            "pubtype": "",
            "title": "T",
        },
        {
            "pmid": "2",
            "doi": "https://doi.org/10.1000%2FABC%28x%29",
            "journal": "J",
            "pmcid": "",
            "pubdate": "2026",
            "pubtype": "",
            "title": "T",
        },
        {
            "pmid": "3",
            "doi": None,
            "journal": "J",
            "pmcid": "",
            "pubdate": "2026",
            "pubtype": "",
            "title": "T",
        },
    ]
    append = Mock(return_value=3)
    monkeypatch.setattr(pubmed_metadata, "append_df_to_sql", append)
    data = pd.DataFrame(rows) if as_dataframe else rows
    assert pubmed_metadata.add_metadata_to_db(object(), data) == 3
    saved = append.call_args.args[0]
    assert saved["doi"].iloc[:2].tolist() == ["10.1000/abc", "10.1000/abc(x)"]
    assert pd.isna(saved["doi"].iloc[2])
    assert (data.iloc[0]["doi"] if as_dataframe else data[0]["doi"]) == " DOI: 10.1000/ABC "
