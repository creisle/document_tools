from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
from lxml import etree

from document_tools.clients import pubmed_abstracts
from document_tools.clients.ncbi import EFETCH_URL

from .helpers import RecordedSession

DATA = Path(__file__).parent / "data" / "api"


def _abstract(
    *,
    pmid: str = "42561022",
    xml: str = "<PubmedArticle />",
    md: str | None = None,
    text: str | None = None,
) -> dict:
    return {
        "id": 1,
        "pmid": pmid,
        "xml": xml,
        "md": md,
        "text": text,
        "last_updated_at": "2025-01-01",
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


def test_create_db_table_contains_all_abstract_formats():
    conn = _RecordingConnection()

    pubmed_abstracts.create_db_table(conn)

    assert len(conn.calls) == 1

    sql = conn.calls[0][0]

    assert "pmid TEXT NOT NULL UNIQUE" in sql
    assert "xml TEXT NOT NULL" in sql
    assert "md TEXT" in sql
    assert "text TEXT" in sql


def test_get_abstracts_from_db_without_ids_returns_all_rows():
    rows = [_abstract(pmid="1"), _abstract(pmid="2")]
    conn = _RecordingConnection(rows)

    result = pubmed_abstracts.get_abstracts_from_db(conn)

    assert result == rows
    assert len(conn.calls) == 1
    assert conn.calls[0][1] is None
    assert conn.calls[0][0] == f"SELECT * FROM {pubmed_abstracts.TABLE_NAME}"


def test_get_abstracts_from_db_chunks_requested_ids():
    conn = _RecordingConnection([_abstract()])

    pubmed_abstracts.get_abstracts_from_db(conn, ["1", "2", "3"], chunk_size=2)

    assert len(conn.calls) == 2

    assert conn.calls[0][1] == ["1", "2"]
    assert conn.calls[1][1] == ["3"]

    assert "pmid IN (%s, %s)" in conn.calls[0][0]
    assert "pmid IN (%s)" in conn.calls[1][0]


@pytest.mark.parametrize("as_dataframe", [False, True])
def test_add_abstracts_to_db_uses_expected_upsert(monkeypatch, as_dataframe):
    document = {
        "pmid": "42561022",
        "xml": "<PubmedArticle />",
        "text": "plain text",
        "md": "# markdown",
    }

    captured = {}

    def fake_append_df_to_sql(df, table, conn, conflict_columns, update_columns):
        captured["df"] = df.copy()
        captured["table"] = table
        captured["conn"] = conn
        captured["conflict_columns"] = conflict_columns
        captured["update_columns"] = update_columns

    monkeypatch.setattr(pubmed_abstracts, "append_df_to_sql", fake_append_df_to_sql)

    documents = pd.DataFrame.from_records([document]) if as_dataframe else [document]

    conn = object()

    pubmed_abstracts.add_abstracts_to_db(conn, documents)

    assert captured["table"] == pubmed_abstracts.TABLE_NAME
    assert captured["conn"] is conn

    assert captured["conflict_columns"] == ["pmid"]
    assert captured["update_columns"] == ["xml", "text", "md"]

    row = captured["df"].iloc[0]

    assert row["pmid"] == "42561022"
    assert row["xml"] == "<PubmedArticle />"
    assert row["text"] == "plain text"
    assert row["md"] == "# markdown"


def test_fetch_abstracts_from_api_chunks_requests():
    fixture = DATA / "pubmed_efetch_abstracts.xml"
    session = RecordedSession(fixture)

    requested = ["42561022", "32897884", "31971751"]

    result = pubmed_abstracts.fetch_abstracts_from_api(requested, chunk_size=2, session=session)

    assert set(requested) <= set(result)

    assert session.calls == [
        {"url": EFETCH_URL, "params": {"db": "pubmed", "id": "42561022,32897884"}, "kwargs": {}},
        {"url": EFETCH_URL, "params": {"db": "pubmed", "id": "31971751"}, "kwargs": {}},
    ]


def test_fetch_abstracts_from_api_rejects_pmcids():
    session = Mock()

    with pytest.raises(AssertionError, match="a PMCID was input"):
        pubmed_abstracts.fetch_abstracts_from_api(["PMC8279135"], session=session)

    session.get.assert_not_called()


def test_fetch_abstracts_from_api_retries_invalid_xml(monkeypatch):
    first = Mock()
    first.from_cache = True
    first.url = "https://example.test/first"
    first.raise_for_status.return_value = None

    second = Mock()
    second.from_cache = True
    second.url = "https://example.test/second"
    second.raise_for_status.return_value = None

    session = Mock()
    session.get.side_effect = [first, second]

    calls = []

    def fake_split_xml_article_sets(response):
        calls.append(response)

        if response is first:
            raise etree.XMLSyntaxError("bad xml", 1, 1, 1)

        return {"42561022": "<PubmedArticle />"}

    monkeypatch.setattr(pubmed_abstracts, "split_xml_article_sets", fake_split_xml_article_sets)

    result = pubmed_abstracts.fetch_abstracts_from_api(["42561022"], session=session)

    assert result == {"42561022": "<PubmedArticle />"}

    assert session.get.call_count == 2

    assert session.get.call_args_list[0].args == (EFETCH_URL,)
    assert session.get.call_args_list[0].kwargs == {"params": {"db": "pubmed", "id": "42561022"}}

    assert session.get.call_args_list[1].args == (EFETCH_URL,)
    assert session.get.call_args_list[1].kwargs == {
        "params": {"db": "pubmed", "id": "42561022"},
        "force_refresh": True,
    }


def test_load_abstracts_from_api_only_fetches_missing_ids(monkeypatch):
    existing = [_abstract(pmid="42561022")]

    monkeypatch.setattr(pubmed_abstracts, "get_abstracts_from_db", lambda conn, ids: existing)

    fetched = []

    def fake_fetch(ids):
        fetched.extend(ids)
        return {"32897884": "<PubmedArticle />"}

    monkeypatch.setattr(pubmed_abstracts, "fetch_abstracts_from_api", fake_fetch)

    inserted = []

    monkeypatch.setattr(
        pubmed_abstracts, "add_abstracts_to_db", lambda conn, records: inserted.extend(records)
    )

    pubmed_abstracts.load_abstracts_from_api(Mock(), ["42561022", "32897884"])

    assert fetched == ["32897884"]

    assert inserted == [{"pmid": "32897884", "xml": "<PubmedArticle />", "text": None, "md": None}]


def test_load_abstracts_from_api_warns_about_unresolved_ids(monkeypatch, caplog):
    monkeypatch.setattr(pubmed_abstracts, "get_abstracts_from_db", lambda conn, ids: [])

    monkeypatch.setattr(
        pubmed_abstracts, "fetch_abstracts_from_api", lambda ids: {"42561022": "<PubmedArticle />"}
    )

    monkeypatch.setattr(pubmed_abstracts, "add_abstracts_to_db", lambda conn, records: None)

    pubmed_abstracts.load_abstracts_from_api(Mock(), ["42561022", "99999999"])

    assert "some IDs could not be found via PubMed" in caplog.text
    assert "99999999" in caplog.text


def test_load_abstracts_from_api_does_not_write_when_nothing_found(monkeypatch):
    monkeypatch.setattr(pubmed_abstracts, "get_abstracts_from_db", lambda conn, ids: [])

    monkeypatch.setattr(pubmed_abstracts, "fetch_abstracts_from_api", lambda ids: {})

    add = Mock()

    monkeypatch.setattr(pubmed_abstracts, "add_abstracts_to_db", add)

    pubmed_abstracts.load_abstracts_from_api(Mock(), ["99999999"])

    add.assert_not_called()


def test_populate_formats_generates_only_missing_formats(monkeypatch):
    documents = [
        _abstract(pmid="1", xml="<one />", text=None, md=None),
        _abstract(pmid="2", xml="<two />", text="existing text", md=None),
        _abstract(pmid="3", xml="<three />", text=None, md="existing md"),
        _abstract(pmid="4", xml="<four />", text="existing text", md="existing md"),
    ]

    calls = []

    def fake_convert_format(input_format, output_format, content, source_type):
        calls.append((input_format, output_format, content, source_type))

        return f"{output_format}:{content}"

    monkeypatch.setattr(pubmed_abstracts, "convert_format", fake_convert_format)

    written = []

    monkeypatch.setattr(
        pubmed_abstracts, "add_abstracts_to_db", lambda conn, records: written.extend(records)
    )

    result = pubmed_abstracts._populate_formats(Mock(), documents)

    assert result is documents

    assert calls == [
        ("xml", "txt", "<one />", "pubmed"),
        ("xml", "md", "<one />", "pubmed"),
        ("xml", "md", "<two />", "pubmed"),
        ("xml", "txt", "<three />", "pubmed"),
    ]

    assert documents[0]["text"] == "txt:<one />"
    assert documents[0]["md"] == "md:<one />"

    assert documents[1]["text"] == "existing text"
    assert documents[1]["md"] == "md:<two />"

    assert documents[2]["text"] == "txt:<three />"
    assert documents[2]["md"] == "existing md"

    assert documents[3]["text"] == "existing text"
    assert documents[3]["md"] == "existing md"

    assert [row["pmid"] for row in written] == ["1", "2", "3"]


def test_populate_formats_does_not_write_when_formats_already_exist(monkeypatch):
    documents = [_abstract(text="existing text", md="existing md")]

    convert = Mock()
    write = Mock()

    monkeypatch.setattr(pubmed_abstracts, "convert_format", convert)
    monkeypatch.setattr(pubmed_abstracts, "add_abstracts_to_db", write)

    result = pubmed_abstracts._populate_formats(Mock(), documents)

    assert result is documents

    convert.assert_not_called()
    write.assert_not_called()


def test_get_abstracts_merges_metadata_and_preserves_requested_order(monkeypatch):
    conn = Mock()

    metadata = [
        {
            "id": 101,
            "last_updated_at": "2025-01-01",
            "pmid": "2",
            "pmcid": "PMC2",
            "doi": "doi-2",
            "journal": "journal-2",
            "pubdate": "2024",
            "pubtype": "Journal Article",
            "title": "title-2",
        },
        {
            "id": 102,
            "last_updated_at": "2025-01-01",
            "pmid": "1",
            "pmcid": "PMC1",
            "doi": "doi-1",
            "journal": "journal-1",
            "pubdate": "2023",
            "pubtype": "Journal Article",
            "title": "title-1",
        },
    ]

    get_metadata = Mock(return_value=metadata)

    monkeypatch.setattr(pubmed_abstracts, "get_metadata", get_metadata)

    load = Mock()

    monkeypatch.setattr(pubmed_abstracts, "load_abstracts_from_api", load)

    abstracts = [
        _abstract(pmid="1", text="text 1", md="md 1"),
        _abstract(pmid="2", text="text 2", md="md 2"),
    ]

    monkeypatch.setattr(pubmed_abstracts, "get_abstracts_from_db", lambda db_conn, ids: abstracts)

    monkeypatch.setattr(pubmed_abstracts, "_populate_formats", lambda db_conn, documents: documents)

    result = pubmed_abstracts.get_abstracts(["2", "1"], conn=conn, strict=True)

    assert result["pmid"].tolist() == ["2", "1"]

    assert result["title"].tolist() == ["title-2", "title-1"]

    get_metadata.assert_called_once_with(["2", "1"], conn, strict=True)

    load.assert_called_once_with(conn, ["2", "1"])

    conn.close.assert_not_called()


def test_get_abstracts_handles_no_abstract_documents(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(
        pubmed_abstracts,
        "get_metadata",
        lambda ids, db_conn, strict=False: [
            {
                "id": 1,
                "last_updated_at": "2025-01-01",
                "pmid": "42561022",
                "pmcid": "PMC13462832",
                "doi": "10.1073/pnas.2526551123",
                "journal": "PNAS",
                "pubdate": "2026",
                "pubtype": "Journal Article",
                "title": "Example",
            }
        ],
    )

    monkeypatch.setattr(pubmed_abstracts, "load_abstracts_from_api", lambda conn, ids: None)

    monkeypatch.setattr(pubmed_abstracts, "get_abstracts_from_db", lambda conn, ids: [])

    monkeypatch.setattr(pubmed_abstracts, "_populate_formats", lambda conn, documents: documents)

    result = pubmed_abstracts.get_abstracts(["42561022"], conn=conn)

    assert len(result) == 0

    assert "pmid" in result.columns


def test_get_abstracts_manages_connection_when_none_supplied(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(pubmed_abstracts, "connect", lambda: conn)

    create_abstract_table = Mock()

    monkeypatch.setattr(pubmed_abstracts, "create_db_table", create_abstract_table)

    from document_tools.clients import pubmed_metadata

    create_metadata_table = Mock()

    monkeypatch.setattr(pubmed_metadata, "create_db_table", create_metadata_table)

    monkeypatch.setattr(
        pubmed_abstracts,
        "get_metadata",
        lambda ids, db_conn, strict=False: [
            {
                "id": 1,
                "last_updated_at": "2025-01-01",
                "pmid": "42561022",
                "pmcid": "PMC13462832",
                "doi": "doi",
                "journal": "journal",
                "pubdate": "2026",
                "pubtype": "Journal Article",
                "title": "title",
            }
        ],
    )

    monkeypatch.setattr(pubmed_abstracts, "load_abstracts_from_api", lambda db_conn, ids: None)

    monkeypatch.setattr(
        pubmed_abstracts,
        "get_abstracts_from_db",
        lambda db_conn, ids: [_abstract(pmid="42561022", text="text", md="md")],
    )

    monkeypatch.setattr(pubmed_abstracts, "_populate_formats", lambda db_conn, documents: documents)

    result = pubmed_abstracts.get_abstracts(["42561022"])

    assert result["pmid"].tolist() == ["42561022"]

    create_abstract_table.assert_called_once_with(conn)
    create_metadata_table.assert_called_once_with(conn)

    conn.close.assert_called_once_with()


def test_fetch_abstracts_from_real_recorded_response():
    session = RecordedSession(DATA / "pubmed_efetch_42561022_32897884_31971751.xml")

    requested = ["42561022", "32897884", "31971751"]

    result = pubmed_abstracts.fetch_abstracts_from_api(requested, session=session)

    assert set(requested) <= set(result)

    for pmid in requested:
        assert pmid in result

        root = etree.fromstring(result[pmid].encode())
        assert root.tag in {"PubmedArticle", "PubmedBookArticle"}

    assert session.calls == [
        {
            "url": EFETCH_URL,
            "params": {"db": "pubmed", "id": "42561022,32897884,31971751"},
            "kwargs": {},
        }
    ]
