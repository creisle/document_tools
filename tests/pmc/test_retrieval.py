from __future__ import annotations

from unittest.mock import Mock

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
