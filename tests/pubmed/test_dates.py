"""Expected-value tests and regression coverage for stored PubMed date formats."""

import logging
from datetime import date, datetime

import pytest

from document_tools.clients.pubmed_dates import normalize_pubdate, normalize_publication_dates

EXAMPLES = [
    ("2020", "2020-01-01"),
    ("2024 Feb 29", "2024-02-29"),
    ("2020 Jan 1", "2020-01-01"),
    ("2020-02-29", "2020-02-29"),
    ("2020/02/29", "2020-02-29"),
    ("2020.02.29", "2020-02-29"),
    ("2020 02 29", "2020-02-29"),
    ("2020-02", "2020-02-01"),
    ("2020/02", "2020-02-01"),
    ("2020.02", "2020-02-01"),
    ("2020 2", "2020-02-01"),
    ("2020 October", "2020-10-01"),
    ("2020 Oct.", "2020-10-01"),
    ("2018 Oct.-Dec.", "2018-10-01"),
    ("2019 September-October,", "2019-09-01"),
    ("2021 Avril", "2021-04-01"),
    ("2016 Mayo-Agosto", "2016-05-01"),
    ("2020 Sept", "2020-09-01"),
    ("2020 SEPT. 2", "2020-09-02"),
    (" 2020   Feb\t29 \n", "2020-02-29"),
    ("1956-1961", "1956-01-01"),
    ("2019/2020", "2019-01-01"),
    ("2020–2021", "2020-01-01"),
    ("2020 — 2021", "2020-01-01"),
    ("2016 09-10", "2016-09-01"),
    ("2020 Jan-Feb", "2020-01-01"),
    ("2020 Jan/Feb", "2020-01-01"),
    ("2017 Jan-Feb 2017", "2017-01-01"),
    ("2021 Jul-Aug 01", "2021-07-01"),
    ("2020 Dec-Jan", "2020-12-01"),
    ("1984 Nov-1985 Jan", "1984-11-01"),
    ("1980 Nov 18-25", "1980-11-18"),
    ("1984 Jun 28-Jul 4", "1984-06-28"),
    ("2020 Dec 30-2021 Jan 2", "2020-12-30"),
    ("2020-01-01/2020-02-29", "2020-01-01"),
    ("2020-01-01 to 2020-02-29", "2020-01-01"),
    ("2017 1st Quarter", "2017-01-01"),
    ("2020 1 Quarter", "2020-01-01"),
]


@pytest.mark.parametrize("raw,expected", EXAMPLES)
def test_publication_date_expected_values(raw, expected):
    assert normalize_pubdate(raw) == date.fromisoformat(expected)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2019 Dec 31", "2019-12-31"),
        ("2020 Jan 1", "2020-01-01"),
        ("2020 Feb 28", "2020-02-28"),
        ("2020 Feb 29", "2020-02-29"),
        ("2020 Mar 1", "2020-03-01"),
        ("2020 Apr 30", "2020-04-30"),
        ("2020 May 1", "2020-05-01"),
        ("2000 Feb 29", "2000-02-29"),
    ],
)
def test_exact_dates_at_year_month_and_leap_boundaries(raw, expected):
    assert normalize_pubdate(raw) == date.fromisoformat(expected)


@pytest.mark.parametrize(
    "raw,before,on",
    [
        ("2020", "2019-12-31", "2020-01-01"),
        ("2020 Feb", "2020-01-31", "2020-02-01"),
        ("2020 Dec-Jan", "2020-11-30", "2020-12-01"),
        ("2020 Feb 29", "2020-02-28", "2020-02-29"),
    ],
)
def test_cutoff_excludes_day_before_and_includes_period_start(raw, before, on):
    normalized = normalize_pubdate(raw)
    assert normalized > date.fromisoformat(before)
    assert normalized <= date.fromisoformat(on)


@pytest.mark.parametrize(
    "season,month", [("Spring", 4), ("Summer", 7), ("Fall", 10), ("Autumn", 10), ("Winter", 1)]
)
def test_seasons_use_pubmed_quarter_starts(season, month, caplog):
    assert normalize_pubdate(f"2020 {season}") == date(2020, month, 1)
    assert not caplog.records


@pytest.mark.parametrize("raw", ["2020 unknown", "circa 2020", "2020 [SEASON]"])
def test_ambiguous_text_uses_earliest_explicit_year(raw, caplog):
    assert normalize_pubdate(raw) == date(2020, 1, 1)
    assert "year-start bound" in caplog.text


@pytest.mark.parametrize(
    "raw",
    [
        "2020 Feb 30",
        "2019 Feb 29",
        "1900 Feb 29",
        "2020 Apr 31",
        "2020 00",
        "2020 13",
        "2020 Jan 0",
        "2020 Jan 32",
        "0000",
        "2021-2020",
        "2020 Nov 25-18",
        "2020 Feb 28-30",
        "2020 Feb 30-Mar 1",
        "2020 Jan-2019 Feb",
        "2020 Jan-Feb 2019",
        "2020-02-02/2020-01-01",
        "2020-02-30/2020-03-01",
        "not a date",
        "Spring",
        "12345",
        "20 Jan 1",
        "99999 Jan 1",
        2020,
        [],
        {},
        float("nan"),
    ],
)
def test_invalid_values_return_none_and_warn(raw, caplog):
    assert normalize_pubdate(raw) is None
    assert any(record.levelno >= logging.WARNING for record in caplog.records)


@pytest.mark.parametrize("raw", [None, "", " ", "\t\n"])
def test_absent_values_are_unavailable(raw, caplog):
    assert normalize_pubdate(raw) is None
    assert not caplog.records


@pytest.mark.parametrize("raw", [date(2020, 2, 29), datetime(2020, 2, 29, 23, 59)])
def test_date_objects_return_plain_dates(raw):
    result = normalize_pubdate(raw)
    assert type(result) is date
    assert result == date(2020, 2, 29)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1980 Spring-Summer", "1980-04-01"),
        ("1980 Winter-Spring", "1980-01-01"),
        ("1980 Fall-Winter", "1980-10-01"),
        ("2020 Spring-2021 Winter", "2020-04-01"),
    ],
)
def test_season_ranges_use_the_starting_season(raw, expected):
    assert normalize_pubdate(raw) == date.fromisoformat(expected)


def test_reversed_explicit_season_years_are_invalid():
    assert normalize_pubdate("2021 Winter-2020 Spring") is None


@pytest.mark.parametrize(
    "displayed,electronic,expected",
    [
        ("2020", "2017 Dec 19", "2017-12-19"),
        ("2020 Apr-Jun", "2017 Dec 19", "2017-12-19"),
        ("2020 Jan-Mar", "2017 Dec 10", "2017-12-10"),
        ("2020", "2026 Oct 15", "2020-01-01"),
        ("2020 Feb 3", "2020 Feb 3", "2020-02-03"),
        ("2020 Feb", "2020 Jan", "2020-01-01"),
        ("2020 Jan", "2020 Feb", "2020-01-01"),
        ("2020 Summer", "2020 Spring", "2020-04-01"),
        ("2020", None, "2020-01-01"),
        (None, "2020", "2020-01-01"),
        ("", "2020", "2020-01-01"),
        ("2020", "", "2020-01-01"),
        ("invalid", "2020", "2020-01-01"),
        ("2020", "invalid", "2020-01-01"),
        ("2020 Feb 30", "2019 Feb 28", "2019-02-28"),
        (date(2020, 1, 1), date(2019, 12, 31), "2019-12-31"),
        (None, None, None),
        ("", "", None),
        ("invalid", "invalid", None),
    ],
)
def test_search_date_uses_earliest_valid_publication_date(displayed, electronic, expected):
    result = normalize_publication_dates(displayed, electronic)
    assert result == (date.fromisoformat(expected) if expected else None)
