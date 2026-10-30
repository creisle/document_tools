"""Cutoff filtering must precede downloads and preserve connection ownership."""

import logging
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from document_tools.clients import pubmed_abstracts as m


def _abstract_records(conn, pmids):
    """Return only requested abstract rows, with IDs distinct from metadata IDs."""
    return [
        {
            "pmid": pmid,
            "id": 100 + int(pmid),
            "last_updated_at": "2020-02-01",
            "xml": "<article/>",
            "md": f"Article {pmid}",
            "text": f"Article {pmid}",
        }
        for pmid in pmids
    ]


@pytest.fixture
def io(monkeypatch):
    metadata = [
        {
            "last_updated_at": "2020-01-01",
            "id": 1,
            "pmid": "1",
            "pubdate": "2020 Jan 1",
            "pubdate_search": date(2020, 1, 1),
        },
        {
            "last_updated_at": "2020-01-01",
            "id": 2,
            "pmid": "2",
            "pubdate": "2020 Jan 2",
            "pubdate_search": date(2020, 1, 2),
        },
        {
            "last_updated_at": "2020-01-01",
            "id": 3,
            "pmid": "3",
            "pubdate": "2020",
            "pubdate_search": date(2020, 1, 1),
        },
        {
            "last_updated_at": "2020-01-01",
            "id": 4,
            "pmid": "4",
            "pubdate": "2030 Jan 1",
            "pubdate_search": date(2030, 1, 1),
        },
    ]
    reader = Mock(return_value=metadata)
    download = Mock()
    abstracts = Mock(side_effect=_abstract_records)
    formats = Mock(side_effect=lambda conn, records: records)
    connect = Mock(return_value=Mock())
    schema = Mock()
    meta_schema = Mock()
    for name, value in [
        ("get_metadata", reader),
        ("load_abstracts_from_api", download),
        ("get_abstracts_from_db", abstracts),
        ("_populate_formats", formats),
        ("connect", connect),
        ("create_db_table", schema),
        ("create_metadata_table", meta_schema),
    ]:
        monkeypatch.setattr(m, name, value)
    return {
        "reader": reader,
        "download": download,
        "abstracts": abstracts,
        "formats": formats,
        "connect": connect,
        "schema": schema,
        "meta_schema": meta_schema,
    }


def test_cutoff_includes_exact_boundary_and_excludes_future(io):
    conn = Mock()
    result = m.get_abstracts(["1", "2", "3", "4"], conn, cutoff_date="2020-01-01")
    assert result.pmid.tolist() == ["1", "3"]
    assert result.id.tolist() == [101, 103]
    assert "id_x" not in result.columns and "id_y" not in result.columns
    io["download"].assert_called_once_with(conn, ["1", "3"])
    io["abstracts"].assert_called_once_with(conn, ["1", "3"])
    assert not conn.close.called


@pytest.mark.parametrize(
    "cutoff,expected",
    [
        ("2019-12-31", []),
        ("2020-01-01", ["1", "3"]),
        ("2020-01-02", ["1", "2", "3"]),
        ("2020-12-30", ["1", "2", "3"]),
        ("2020-12-31", ["1", "2", "3"]),
        ("2021-01-01", ["1", "2", "3"]),
    ],
)
def test_cutoff_boundaries_use_normalized_dates(io, cutoff, expected):
    m.get_abstracts(["1", "2", "3", "4"], Mock(), cutoff_date=cutoff)
    if expected:
        assert io["download"].call_args.args[1] == expected
    else:
        io["download"].assert_not_called()
        io["abstracts"].assert_not_called()
        io["formats"].assert_not_called()


@pytest.mark.parametrize("raw", ["Unknown", "2025", None, "2020 Spring"])
def test_filter_uses_stored_value_without_reparsing_raw(io, raw):
    io["reader"].return_value = [
        {
            "id": 1,
            "last_updated_at": "2020-01-01",
            "pmid": "1",
            "pubdate": raw,
            "pubdate_search": date(2020, 1, 1),
        }
    ]
    assert m.get_abstracts(["1"], Mock(), cutoff_date="2020-01-01").pmid.tolist() == ["1"]


def test_no_cutoff_preserves_unknown_and_future_records(io, caplog):
    io["reader"].return_value[3].update(pubdate="Unknown", pubdate_search=None)
    m.get_abstracts(["1", "2", "3", "4"], Mock())
    assert io["download"].call_args.args[1] == ["1", "2", "3", "4"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_no_cutoff_does_not_require_search_column(io):
    io["reader"].return_value = [
        {"id": 1, "last_updated_at": "2020-01-01", "pmid": "1", "pubdate": "Unknown"}
    ]
    assert m.get_abstracts(["1"], Mock()).pmid.tolist() == ["1"]


def test_missing_search_column_has_actionable_error(io):
    io["reader"].return_value = [
        {"id": 1, "last_updated_at": "2020-01-01", "pmid": "1", "pubdate": "2020"}
    ]
    with pytest.raises(ValueError, match="backfill"):
        m.get_abstracts(["1"], Mock(), cutoff_date="2020-01-01")
    io["download"].assert_not_called()


@pytest.mark.parametrize(
    "cutoff", ["2020", "2020-1-01", "2020/01/01", "2020-02-30", "", "2020-01-01T00:00:00"]
)
def test_invalid_cutoff_fails_before_database_or_network_access(io, cutoff):
    with pytest.raises(ValueError):
        m.get_abstracts(["1"], cutoff_date=cutoff)
    io["connect"].assert_not_called()
    io["reader"].assert_not_called()


@pytest.mark.parametrize("cutoff", [None, "2020-01-01"])
def test_empty_metadata_returns_empty_frame_without_fetch(io, cutoff):
    io["reader"].return_value = []
    result = m.get_abstracts([], Mock(), cutoff_date=cutoff)
    assert result.empty
    assert {"pmid", "xml", "pubdate", "pubdate_search"} <= set(result.columns)
    io["download"].assert_not_called()
    io["formats"].assert_not_called()


@pytest.mark.parametrize("failure", [None, "metadata", "download", "format"])
def test_owned_connection_closed_on_success_or_error(io, failure):
    io["reader"].return_value = io["reader"].return_value[:1]
    conn = io["connect"].return_value
    if failure:
        io[
            {"metadata": "reader", "download": "download", "format": "formats"}[failure]
        ].side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            m.get_abstracts(["1"])
    else:
        m.get_abstracts(["1"])
    conn.close.assert_called_once()
    io["schema"].assert_called_once_with(conn)
    io["meta_schema"].assert_called_once_with(conn)


def test_supplied_connection_stays_open_on_error(io):
    conn = Mock()
    io["reader"].side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        m.get_abstracts(["1"], conn)
    conn.close.assert_not_called()
    io["connect"].assert_not_called()
    io["schema"].assert_not_called()


def test_strict_is_forwarded_to_metadata_lookup(io):
    io["reader"].return_value = io["reader"].return_value[:1]
    conn = Mock()
    m.get_abstracts(["1"], conn, strict=True, cutoff_date="2020-01-01")
    io["reader"].assert_called_once_with(["1"], conn, strict=True)


def test_retained_results_follow_requested_order(io):
    io["reader"].return_value = [
        {"id": 1, "last_updated_at": "2020-01-01", "pmid": "1", "pubdate_search": date(2020, 1, 1)},
        {"id": 2, "last_updated_at": "2020-01-01", "pmid": "2", "pubdate_search": date(2020, 1, 1)},
    ]
    io["abstracts"].side_effect = None
    io["abstracts"].return_value = [{"pmid": "1", "xml": "one"}, {"pmid": "2", "xml": "two"}]
    result = m.get_abstracts(["2", "1"], Mock(), cutoff_date="2020-01-01")
    assert result.pmid.tolist() == ["2", "1"]
    assert "_sort_order" not in result.columns


def test_filter_preserves_original_frame_and_nondefault_index():
    frame = pd.DataFrame(
        {
            "pubdate_search": [date(2020, 1, 1), date(2021, 1, 1), date(2021, 1, 1)],
            "pmid": ["1", "2", "3"],
        },
        index=[8, 4, 6],
    )
    original = frame.copy(deep=True)
    result = m._filter_metadata_by_cutoff(frame, date(2020, 1, 1))
    assert result.index.tolist() == [8]
    pd.testing.assert_frame_equal(frame, original)


@pytest.mark.parametrize("missing", [None, pd.NaT, float("nan")])
def test_missing_search_dates_raise(missing):
    frame = pd.DataFrame({"pubdate_search": pd.Series([missing], dtype=object), "pmid": ["1"]})
    with pytest.raises(ValueError, match="1 articles have no pubdate_search") as error:
        m._filter_metadata_by_cutoff(frame, date(2020, 1, 1))
    assert len(error.value.args) == 1


def test_earlier_electronic_date_allows_article_before_print_year(io):
    io["reader"].return_value = [
        {
            "id": 1,
            "last_updated_at": "2020-01-01",
            "pmid": "1",
            "pubdate": "2020 Apr-Jun",
            "epubdate": "2017 Dec 19",
            "pubdate_search": date(2017, 12, 19),
        }
    ]
    result = m.get_abstracts(["1"], Mock(), cutoff_date="2019-12-31")
    assert result.pmid.tolist() == ["1"]
    assert result.epubdate.tolist() == ["2017 Dec 19"]
    assert io["download"].call_args.args[1] == ["1"]


def test_missing_normalized_date_stops_before_abstract_downloads(io):
    io["reader"].return_value[3]["pubdate_search"] = None
    with pytest.raises(ValueError, match="1 articles have no pubdate_search"):
        m.get_abstracts(["1", "2", "3", "4"], Mock(), cutoff_date="2020-01-01")
    io["download"].assert_not_called()
    io["abstracts"].assert_not_called()


@pytest.mark.parametrize("column", ["id", "last_updated_at"])
def test_missing_required_metadata_columns_are_not_ignored(io, column):
    for record in io["reader"].return_value:
        record.pop(column)
    with pytest.raises(KeyError, match=column):
        m.get_abstracts(["1"], Mock())
    io["download"].assert_not_called()
