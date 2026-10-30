from unittest.mock import Mock

from document_tools.clients import pubmed_metadata as m


def test_schema_supports_new_and_existing_databases(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(m, "create_doi_miss_table", Mock())
    m.create_db_table(conn)
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert "pubdate_search DATE" in statements[0]
    assert "ALTER TABLE article_metadata ADD COLUMN IF NOT EXISTS pubdate_search DATE" in statements
    assert not any("UPDATE " in statement for statement in statements)
    assert not any(
        "pubdate_search" in statement and "CREATE INDEX" in statement for statement in statements
    )


def test_schema_adds_electronic_date_to_existing_tables(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(m, "create_doi_miss_table", Mock())
    m.create_db_table(conn)
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert "epubdate TEXT" in statements[0]
    assert "ALTER TABLE article_metadata ADD COLUMN IF NOT EXISTS epubdate TEXT" in statements
