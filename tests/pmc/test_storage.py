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
