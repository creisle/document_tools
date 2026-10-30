"""Crossref publication periods and cutoff behavior for DOI-only abstracts."""

import json
from datetime import date
from unittest.mock import Mock

import pytest

from document_tools.clients import crossref_abstracts as m
from document_tools.parsers.crossref import publication_date_search


@pytest.mark.parametrize(
    "record,expected",
    [
        (
            {
                "published-print": {"date-parts": [[2020, 6, 2]]},
                "published-online": {"date-parts": [[2019, 12, 31]]},
            },
            date(2019, 12, 31),
        ),
        (
            {
                "published-print": {"date-parts": [[2019, 12, 31]]},
                "published-online": {"date-parts": [[2020, 6, 2]]},
            },
            date(2019, 12, 31),
        ),
        ({"published-online": {"date-parts": [[2020]]}}, date(2020, 1, 1)),
        ({"published-print": {"date-parts": [[2020, 2]]}}, date(2020, 2, 1)),
        ({"issued": {"date-parts": [[2020, 2, 29]]}}, date(2020, 2, 29)),
        ({"published": {"date-parts": [[2020, 1, 1]]}}, date(2020, 1, 1)),
        (
            {"published-print": {"date-parts": [[2020]]}, "issued": {"date-parts": [[1900]]}},
            date(2020, 1, 1),
        ),
        (
            {
                "published-print": {"date-parts": [[2020, 2, 30]]},
                "published-online": {"date-parts": [[2020, 3, 1]]},
            },
            date(2020, 3, 1),
        ),
        (
            {
                "published-online": {"date-parts": [[2020, None]]},
                "issued": {"date-parts": [[2020]]},
            },
            date(2020, 1, 1),
        ),
        ({"published-online": {"date-parts": [[True]]}}, None),
        ({"published-print": {"date-parts": [[2020, 0]]}}, None),
        ({"published-online": {"date-parts": [[2020, 1, 1, 1]]}}, None),
        (
            {
                "created": {"date-parts": [[2019]]},
                "deposited": {"date-parts": [[2020]]},
                "indexed": {"date-parts": [[2021]]},
            },
            None,
        ),
        ({}, None),
    ],
)
def test_crossref_earliest_publication_date(record, expected):
    assert publication_date_search(record) == expected


@pytest.fixture
def services(monkeypatch):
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
    load = Mock()
    formats = Mock(side_effect=lambda conn, rows: rows)
    monkeypatch.setattr(m, "get_abstracts_from_db", read)
    monkeypatch.setattr(m, "load_abstracts_from_api", load)
    monkeypatch.setattr(m, "_populate_formats", formats)
    return read, load, formats


@pytest.mark.parametrize(
    "cutoff,included", [("2019-12-30", False), ("2019-12-31", True), ("2020-01-01", True)]
)
def test_crossref_cutoff_is_inclusive_and_uses_online_date(services, cutoff, included):
    result = m.get_abstracts(["https://doi.org/10.1000/A"], Mock(), strict=True, cutoff_date=cutoff)
    assert result.doi.tolist() == (["10.1000/a"] if included else [])
    assert result.pmid.isna().all() and result.pmcid.isna().all()
    assert "pubdate_search" in result.columns
    converted = services[2].call_args.args[1]
    assert len(converted) == int(included)


def test_no_cutoff_does_not_require_a_date(services):
    services[0].return_value[0].update(json_data="{}", pubdate=None)
    assert len(m.get_abstracts(["10.1000/a"], Mock())) == 1


def test_cutoff_missing_dates_raises_before_conversion(services):
    services[0].return_value[0].update(json_data="{}", pubdate=None)
    with pytest.raises(ValueError, match="10.1000/a"):
        m.get_abstracts(["10.1000/a"], Mock(), cutoff_date="2020-01-01")
    services[2].assert_not_called()


def test_legacy_cache_without_a_normalized_column_uses_json(services):
    assert "pubdate_search" not in services[0].return_value[0]
    result = m.get_abstracts(["10.1000/a"], Mock(), cutoff_date="2019-12-31")
    assert result.iloc[0].pubdate_search == date(2019, 12, 31)


@pytest.mark.parametrize("cutoff", ["2020", "2020-1-01", "2020-02-30", ""])
def test_invalid_cutoff_is_rejected_before_fetch(services, cutoff):
    with pytest.raises(ValueError):
        m.get_abstracts(["10.1000/a"], Mock(), cutoff_date=cutoff)
    services[0].assert_not_called()
    services[1].assert_not_called()


@pytest.mark.parametrize("raw", ["not json", "[]"])
def test_invalid_cached_json_is_not_silently_ignored(services, raw):
    services[0].return_value[0]["json_data"] = raw
    with pytest.raises(ValueError, match="Invalid stored Crossref JSON"):
        m.get_abstracts(["10.1000/a"], Mock(), cutoff_date="2020-01-01")
