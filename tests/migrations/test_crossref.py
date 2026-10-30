import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

from document_tools.clients import crossref_abstracts as abstracts


def test_create_table_and_migration_match():
    connection = Mock()
    abstracts.create_db_table(connection)
    sql = connection.execute.call_args.args[0]
    assert "doi TEXT NOT NULL UNIQUE" in sql
    assert "xml TEXT," in sql
    assert "json_data TEXT NOT NULL" in sql
    migration = Path("migrations/0003_add_crossref_abstracts.sql").read_text()
    assert migration.strip().rstrip(";") == sql.strip()


def test_legacy_cache_without_a_normalized_column_uses_json(monkeypatch):
    row = {
        "doi": "10.1000/a",
        "xml": "<p>Abstract</p>",
        "text": "Abstract",
        "md": "Abstract",
        "pubdate": "2020 Jun",
        "json_data": json.dumps(
            {
                "published-print": {"date-parts": [[2020, 6]]},
                "published-online": {"date-parts": [[2019, 12, 31]]},
            }
        ),
    }
    read = Mock(return_value=[row])
    monkeypatch.setattr(abstracts, "get_abstracts_from_db", read)
    monkeypatch.setattr(abstracts, "load_abstracts_from_api", Mock())
    monkeypatch.setattr(abstracts, "_populate_formats", Mock(side_effect=lambda conn, rows: rows))

    result = abstracts.get_abstracts(["10.1000/a"], Mock(), cutoff_date="2019-12-31")

    assert result.iloc[0].pubdate_search == date(2019, 12, 31)
