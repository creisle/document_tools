"""Persist normalized dates on both insertion and metadata refresh."""

import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from document_tools.clients import pubmed_metadata as m


@pytest.fixture
def record():
    return {
        "pmid": "123",
        "doi": None,
        "journal": "Test journal",
        "pmcid": None,
        "pubdate": "2020 Feb",
        "pubtype": "Journal Article",
        "title": "Test article",
    }


@pytest.fixture
def writer(monkeypatch):
    writer = Mock(return_value=1)
    monkeypatch.setattr(m, "append_df_to_sql", writer)
    return writer


@pytest.mark.parametrize("as_frame", [False, True])
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2020 Feb", date(2020, 2, 1)),
        ("2019 Feb", date(2019, 2, 1)),
        ("2020 Feb 3", date(2020, 2, 3)),
        ("2020", date(2020, 1, 1)),
        ("2020 Spring", date(2020, 4, 1)),
        ("2020 Jan-Feb", date(2020, 1, 1)),
        ("2020 Feb 30", None),
        (None, None),
        ("", None),
        (float("nan"), None),
    ],
)
def test_ingestion_derives_date_and_preserves_raw(record, writer, as_frame, raw, expected):
    record["pubdate"] = raw
    documents = pd.DataFrame([record]) if as_frame else [record.copy()]
    original = documents.copy(deep=True) if as_frame else [record.copy()]
    conn = Mock()
    assert m.add_metadata_to_db(conn, documents) == 1
    frame, table, passed_conn = writer.call_args.args
    assert frame.loc[0, "pubdate_search"] == expected
    assert table == "article_metadata"
    assert passed_conn is conn
    if pd.isna(raw):
        assert pd.isna(frame.loc[0, "pubdate"])
    else:
        assert frame.loc[0, "pubdate"] == raw
    if as_frame:
        pd.testing.assert_frame_equal(documents, original)
    else:
        assert "pubdate_search" not in documents[0]


@pytest.mark.parametrize("as_frame", [False, True])
def test_refresh_recomputes_stale_normalized_value(record, writer, as_frame):
    record["pubdate_search"] = date(1999, 1, 1)
    m.add_metadata_to_db(Mock(), pd.DataFrame([record]) if as_frame else [record])
    assert writer.call_args.args[0].loc[0, "pubdate_search"] == date(2020, 2, 1)
    assert "pubdate_search" in writer.call_args.kwargs["update_columns"]
    assert "pubdate" in writer.call_args.kwargs["update_columns"]
    assert writer.call_args.kwargs["conflict_columns"] == ["pmid"]


def test_missing_raw_date_does_not_preserve_supplied_search_date(record, writer):
    del record["pubdate"]
    record["pubdate_search"] = date(2020, 1, 1)
    m.add_metadata_to_db(Mock(), [record])
    assert writer.call_args.args[0].loc[0, "pubdate_search"] is None


def test_ingestion_handles_empty_input(writer):
    m.add_metadata_to_db(Mock(), [])
    assert writer.call_args.args[0].empty
    assert "pubdate_search" in writer.call_args.args[0]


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


def test_search_date_is_in_write_schema():
    assert "pubdate_search" in m.TABLE_INPUT_COLS


def test_raw_esummary_date_survives_normalization():
    raw = [
        {
            "uid": "123",
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "pubdate": "2020 Spring",
            "articleids": [{"idtype": "pubmed", "value": "123"}],
        }
    ]
    result = m._normalize_pubmed_metadata(raw)
    assert result.loc[0, "pubdate"] == "2020 Spring"
    assert result.loc[0, "pmid"] == "123"
    assert result.loc[0, "pubdate_search"] == date(2020, 4, 1)
    assert set(result.columns) == set(m.TABLE_INPUT_COLS)


@pytest.mark.parametrize("as_frame", [False, True])
@pytest.mark.parametrize(
    "displayed,electronic,expected",
    [
        ("2020 Apr-Jun", "2017 Dec 19", date(2017, 12, 19)),
        ("2020", "2026 Oct 15", date(2020, 1, 1)),
        ("2020 Feb", None, date(2020, 2, 1)),
        (None, "2019", date(2019, 1, 1)),
        ("invalid", "2019", date(2019, 1, 1)),
        ("2020", "invalid", date(2020, 1, 1)),
        (None, None, None),
    ],
)
def test_ingestion_preserves_both_dates_and_uses_earlier(
    record, writer, as_frame, displayed, electronic, expected
):
    record.update(pubdate=displayed, epubdate=electronic)
    m.add_metadata_to_db(Mock(), pd.DataFrame([record]) if as_frame else [record])
    stored = writer.call_args.args[0].iloc[0]
    assert stored.pubdate_search == expected
    assert stored.pubdate == displayed
    assert stored.epubdate == electronic
    assert "epubdate" in writer.call_args.kwargs["update_columns"]


@pytest.mark.parametrize("electronic", [None, "", "2017 Dec 19"])
def test_esummary_optional_electronic_date_does_not_drop_article(electronic):
    raw = [
        {
            "uid": "123",
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "pubdate": "2020 Apr-Jun",
            "articleids": [{"idtype": "pubmed", "value": "123"}],
        }
    ]
    if electronic is not None:
        raw[0]["epubdate"] = electronic
    result = m._normalize_pubmed_metadata(raw)
    assert result.pmid.tolist() == ["123"]
    assert result.loc[0, "epubdate"] == (electronic or "")


def test_mixed_esummary_records_retain_each_electronic_date():
    records = []
    for pmid, electronic in [("1", "2019 Jan 2"), ("2", None), ("3", "2020 Feb 3")]:
        record = {
            "uid": pmid,
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": f"Title {pmid}",
            "pubdate": "2020",
            "articleids": [{"idtype": "pubmed", "value": pmid}],
        }
        if electronic:
            record["epubdate"] = electronic
        records.append(record)
    result = m._normalize_pubmed_metadata(records).set_index("pmid")
    assert result.epubdate.to_dict() == {"1": "2019 Jan 2", "2": "", "3": "2020 Feb 3"}


def test_schema_adds_electronic_date_to_existing_tables(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(m, "create_doi_miss_table", Mock())
    m.create_db_table(conn)
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert "epubdate TEXT" in statements[0]
    assert "ALTER TABLE article_metadata ADD COLUMN IF NOT EXISTS epubdate TEXT" in statements


@pytest.mark.parametrize("displayed", [None, "", "missing"])
def test_esummary_electronic_only_article_survives_normalization(displayed, writer):
    raw = [
        {
            "uid": "123",
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "epubdate": "2017 Dec 19",
            "articleids": [{"idtype": "pubmed", "value": "123"}],
        }
    ]
    if displayed != "missing":
        raw[0]["pubdate"] = displayed
    normalized = m._normalize_pubmed_metadata(raw)
    assert normalized.pmid.tolist() == ["123"]
    m.add_metadata_to_db(Mock(), normalized)
    assert writer.call_args.args[0].iloc[0].pubdate_search == date(2017, 12, 19)


def test_mixed_live_pubmed_and_pmc_identifier_aliases_are_preserved():
    data_dir = Path(__file__).parent / "data" / "api"
    pmc = json.loads((data_dir / "pmc_esummary_identifier_aliases.json").read_text())["result"]
    pubmed = json.loads((data_dir / "pubmed_esummary_34307865.json").read_text())["result"]
    raw = [pubmed["34307865"], *(pmc[uid] for uid in pmc["uids"])]
    result = m._normalize_pubmed_metadata(raw).set_index("pmcid")
    assert set(result.index) == {"PMC8279135", "PMC10639721", "PMC1180821", "PMC133745"}
    assert result.loc["PMC10639721", "pmid"] == ""  # Valid PMC-only article.
    assert result.loc["PMC1180821", "pmid"] == "16029487"
    assert result.loc["PMC133745", "pmid"] == "11940657"
    assert result.loc["PMC8279135", "pmid"] == "34307865"
    assert result.loc["PMC10639721", "pubdate_search"] == date(2023, 11, 1)


def test_identifier_aliases_fill_empty_canonical_values_in_same_record():
    raw = [
        {
            "uid": "123",
            "pubtype": ["Journal Article"],
            "source": "Journal",
            "title": "Title",
            "pubdate": "2020",
            "articleids": [
                {"idtype": "pubmed", "value": ""},
                {"idtype": "pmid", "value": "123"},
                {"idtype": "pmc", "value": ""},
                {"idtype": "pmcid", "value": "PMC123"},
            ],
        }
    ]
    result = m._normalize_pubmed_metadata(raw)
    assert result.pmid.tolist() == ["123"]
    assert result.pmcid.tolist() == ["PMC123"]
