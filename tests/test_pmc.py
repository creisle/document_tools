from __future__ import annotations

from unittest.mock import Mock

import pandas as pd
import pytest

from document_tools.clients import pmc


def _document(
    *,
    pmcid: str = "PMC1",
    xml: str = "<article>content</article>",
    md: str | None = None,
    text: str | None = None,
) -> dict:
    return {
        "id": 1,
        "pmcid": pmcid,
        "version": None,
        "is_historical_ocr": False,
        "is_manuscript": False,
        "is_pmc_openaccess": True,
        "license_code": None,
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


def test_create_db_table_includes_all_three_document_formats():
    conn = _RecordingConnection()

    pmc.create_db_table(conn)

    assert len(conn.calls) == 2

    create_sql = conn.calls[0][0]
    alter_sql = conn.calls[1][0]

    assert "xml TEXT NOT NULL" in create_sql
    assert "md TEXT" in create_sql
    assert "text TEXT" in create_sql

    assert alter_sql == (f"ALTER TABLE {pmc.TABLE_NAME} ADD COLUMN IF NOT EXISTS text TEXT")


def test_get_documents_from_db_without_ids_returns_all_rows():
    rows = [_document(pmcid="PMC1"), _document(pmcid="PMC2")]
    conn = _RecordingConnection(rows)

    result = pmc.get_documents_from_db(conn)

    assert result == rows
    assert len(conn.calls) == 1
    assert conn.calls[0][1] is None
    assert f"SELECT * FROM {pmc.TABLE_NAME}" in conn.calls[0][0]


def test_get_documents_from_db_chunks_requested_ids():
    conn = _RecordingConnection([_document()])

    pmc.get_documents_from_db(conn, ["PMC1", "PMC2", "PMC3"], chunk_size=2)

    assert len(conn.calls) == 2

    assert conn.calls[0][1] == ["PMC1", "PMC2"]
    assert conn.calls[1][1] == ["PMC3"]

    assert "pmcid IN (%s, %s)" in conn.calls[0][0]
    assert "pmcid IN (%s)" in conn.calls[1][0]


@pytest.mark.parametrize("as_dataframe", [False, True])
def test_add_documents_to_db_writes_xml_md_and_text(monkeypatch, as_dataframe):
    document = {
        "pmcid": "PMC1",
        "version": None,
        "is_historical_ocr": False,
        "is_manuscript": False,
        "is_pmc_openaccess": True,
        "license_code": "CC BY",
        "xml": "<article />",
        "md": "# Article",
        "text": "Article",
    }

    captured = {}

    def fake_append(df, table, conn, conflict_columns, update_columns):
        captured["df"] = df
        captured["table"] = table
        captured["conflict_columns"] = conflict_columns
        captured["update_columns"] = update_columns

    monkeypatch.setattr(pmc, "append_df_to_sql", fake_append)

    documents = pd.DataFrame.from_records([document]) if as_dataframe else [document]

    pmc.add_documents_to_db(Mock(), documents)

    assert list(captured["df"].columns) == [
        "pmcid",
        "version",
        "is_historical_ocr",
        "is_manuscript",
        "is_pmc_openaccess",
        "license_code",
        "xml",
        "md",
        "text",
    ]

    row = captured["df"].iloc[0]
    assert row["xml"] == "<article />"
    assert row["md"] == "# Article"
    assert row["text"] == "Article"

    assert captured["table"] == pmc.TABLE_NAME
    assert captured["conflict_columns"] == ["pmcid", "is_manuscript", "is_historical_ocr"]
    assert "xml" in captured["update_columns"]
    assert "md" in captured["update_columns"]
    assert "text" in captured["update_columns"]


def test_load_documents_from_api_skips_already_stored_pmcid(monkeypatch):
    existing = [_document(pmcid="PMC1")]

    monkeypatch.setattr(pmc, "get_documents_from_db", lambda conn, ids: existing)

    get_oa = Mock()
    get_author = Mock()
    get_aws = Mock()

    monkeypatch.setattr(pmc, "get_local_oa_xml", get_oa)
    monkeypatch.setattr(pmc, "get_local_author_xml", get_author)
    monkeypatch.setattr(pmc, "get_xml_files", get_aws)

    result = pmc.load_documents_from_api(Mock(), [" pmc1 "])

    assert result == existing
    get_oa.assert_not_called()
    get_author.assert_not_called()
    get_aws.assert_not_called()


def test_load_documents_from_api_loads_local_oa_and_author_versions(monkeypatch):
    oa_xml = "<article>OA full text</article>"
    author_xml = "<article>Author full text</article>"

    reads = iter([[], [_document(pmcid="PMC1", xml=oa_xml)]])

    monkeypatch.setattr(pmc, "get_documents_from_db", lambda conn, ids: next(reads))
    monkeypatch.setattr(pmc, "get_local_oa_xml", lambda pmcid, base_data_folder: oa_xml)
    monkeypatch.setattr(pmc, "get_local_author_xml", lambda pmcid, base_data_folder: author_xml)
    monkeypatch.setattr(pmc, "is_abstract_only", lambda xml, source_type: False)
    monkeypatch.setattr(
        pmc,
        "get_local_license_data",
        lambda base_data_folder: pd.DataFrame.from_records(
            [{"pmcid": "PMC1", "license_code": "CC BY"}]
        ),
    )

    writes = []

    monkeypatch.setattr(
        pmc, "add_documents_to_db", lambda conn, documents: writes.append(documents.copy())
    )

    get_aws = Mock()
    monkeypatch.setattr(pmc, "get_xml_files", get_aws)

    pmc.load_documents_from_api(Mock(), ["PMC1"], base_data_folder="/unused")

    assert len(writes) == 1

    written = writes[0]
    assert len(written) == 2

    oa = written[written["is_manuscript"] == False].iloc[0]  # noqa: E712
    manuscript = written[written["is_manuscript"] == True].iloc[0]  # noqa: E712

    assert oa["xml"] == oa_xml
    assert bool(oa["is_pmc_openaccess"]) is True
    assert oa["md"] is None
    assert oa["text"] is None
    assert oa["license_code"] == "CC BY"

    assert manuscript["xml"] == author_xml
    assert bool(manuscript["is_manuscript"]) is True
    assert bool(manuscript["is_pmc_openaccess"]) is True
    assert manuscript["md"] is None
    assert manuscript["text"] is None

    get_aws.assert_not_called()


def test_load_documents_from_api_falls_back_to_aws(monkeypatch):
    reads = iter([[], [_document(pmcid="PMC1")]])

    monkeypatch.setattr(pmc, "get_documents_from_db", lambda conn, ids: next(reads))
    monkeypatch.setattr(pmc, "get_local_oa_xml", lambda *args, **kwargs: None)
    monkeypatch.setattr(pmc, "get_local_author_xml", lambda *args, **kwargs: None)

    aws_df = pd.DataFrame.from_records(
        [
            {
                "pmcid": "PMC1",
                "version": 1,
                "is_historical_ocr": False,
                "is_manuscript": False,
                "is_pmc_openaccess": True,
                "license_code": "CC BY",
                "xml": "<article>AWS</article>",
            }
        ]
    )

    monkeypatch.setattr(pmc, "get_xml_files", lambda ids: aws_df.copy())

    written = []

    monkeypatch.setattr(
        pmc, "add_documents_to_db", lambda conn, documents: written.append(documents.copy())
    )

    pmc.load_documents_from_api(Mock(), ["PMC1"], base_data_folder="/unused")

    assert len(written) == 1

    result = written[0]

    assert result.loc[0, "xml"] == "<article>AWS</article>"
    assert result.loc[0, "md"] is None
    assert result.loc[0, "text"] is None


def test_load_documents_from_api_rejects_abstract_only_local_xml_and_uses_aws(monkeypatch):
    reads = iter([[], [_document(pmcid="PMC1")]])

    monkeypatch.setattr(pmc, "get_documents_from_db", lambda conn, ids: next(reads))

    monkeypatch.setattr(
        pmc, "get_local_oa_xml", lambda *args, **kwargs: "<article>abstract only</article>"
    )
    monkeypatch.setattr(pmc, "get_local_author_xml", lambda *args, **kwargs: None)
    monkeypatch.setattr(pmc, "is_abstract_only", lambda xml, source_type: True)

    aws_called = []

    def fake_get_xml_files(ids):
        aws_called.extend(ids)
        return pd.DataFrame.from_records(
            [
                {
                    "pmcid": "PMC1",
                    "version": 1,
                    "is_historical_ocr": False,
                    "is_manuscript": False,
                    "is_pmc_openaccess": True,
                    "license_code": "CC BY",
                    "xml": "<article>full AWS document</article>",
                }
            ]
        )

    monkeypatch.setattr(pmc, "get_xml_files", fake_get_xml_files)
    monkeypatch.setattr(pmc, "add_documents_to_db", lambda conn, documents: None)

    pmc.load_documents_from_api(Mock(), ["PMC1"], base_data_folder="/unused")

    assert aws_called == ["PMC1"]


def test_load_documents_from_api_requires_pmc_ids():
    with pytest.raises(AssertionError, match="some IDs do not start with PMC"):
        pmc.load_documents_from_api(Mock(), ["34307865"])


def test_get_documents_uses_metadata_to_resolve_pmcids(monkeypatch):
    conn = Mock()

    documents = [_document(pmcid="PMC8279135", md="existing md", text="existing text")]

    monkeypatch.setattr(
        pmc, "get_metadata", lambda ids, db_conn: [{"pmid": "34307865", "pmcid": "PMC8279135"}]
    )

    load = Mock()
    monkeypatch.setattr(pmc, "load_documents_from_api", load)
    monkeypatch.setattr(pmc, "get_documents_from_db", lambda db_conn, ids: documents)

    populate = Mock(return_value=documents)
    monkeypatch.setattr(pmc, "_populate_derived_formats", populate)

    result = pmc.get_documents(["34307865"], conn=conn)

    assert result == documents

    load.assert_called_once_with(conn, ["PMC8279135"])
    populate.assert_called_once_with(conn, documents)

    conn.close.assert_not_called()


def test_get_documents_manages_connection_when_none_supplied(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(pmc, "connect", lambda: conn)

    create_pmc_table = Mock()
    monkeypatch.setattr(pmc, "create_db_table", create_pmc_table)

    from document_tools.clients import pubmed_metadata

    create_metadata_table = Mock()
    monkeypatch.setattr(pubmed_metadata, "create_db_table", create_metadata_table)

    monkeypatch.setattr(pmc, "get_metadata", lambda ids, db_conn: [])
    monkeypatch.setattr(pmc, "load_documents_from_api", lambda db_conn, ids: None)
    monkeypatch.setattr(pmc, "get_documents_from_db", lambda db_conn, ids: [])
    monkeypatch.setattr(pmc, "_populate_derived_formats", lambda db_conn, documents: documents)

    result = pmc.get_documents(["99999999"])

    assert result == []

    create_pmc_table.assert_called_once_with(conn)
    create_metadata_table.assert_called_once_with(conn)
    conn.close.assert_called_once_with()
