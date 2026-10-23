"""Normalize stored PubMed publication dates into cutoff search dates."""

import logging
import re
from datetime import date

_MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTH_NUMBERS = {
    spelling: number
    for number, name in enumerate(_MONTH_NAMES, start=1)
    for spelling in (name, name[:3])
}
_MONTH_NUMBERS.update({"sept": 9, "avril": 4, "mayo": 5, "agosto": 8})
_SEASON_MONTHS = {"winter": 1, "spring": 4, "summer": 7, "fall": 10, "autumn": 10}


def _endpoint(year: str, month: str | None = None, day: str | None = None) -> date:
    """Use the start of the given year/month when more precise fields are absent."""
    month_number = (
        1 if month is None else (int(month) if month.isdigit() else _MONTH_NUMBERS[month])
    )
    day_number = int(day) if day is not None else 1
    return date(int(year), month_number, day_number)


def normalize_pubdate(value: str | date | None) -> date | None:
    """Return the start of a publication period for inclusive cutoff filtering.

    Exact days are preserved. Partial dates and ranges use their first possible
    day. Seasons use PubMed-style quarter starts; ambiguous year-bearing text
    uses the earliest stated year's January 1 with a warning. Invalid calendar
    dates and unusable years return None. The raw pubdate is never changed.
    This normalizes the displayed date, not alternate electronic/print dates.
    """
    if isinstance(value, date):
        return date(value.year, value.month, value.day)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        logging.warning("Cannot normalize publication date %r", value)
        return None
    text = " ".join(value.casefold().strip().split()).replace("–", "-").replace("—", "-")
    # ESummary includes month abbreviations with periods and trailing commas.
    text = re.sub(r"(?<=[a-z])\.", "", text).rstrip(" ,.")
    try:
        # In ESummary, a space before two hyphenated numbers denotes months.
        numeric_months = re.fullmatch(r"(\d{4}) (\d{1,2})-(\d{1,2})", text)
        if numeric_months:
            year, month, end_month = numeric_months.groups()
            _endpoint(year, month)  # Validate the starting month as well.
            final_year = str(int(year) + (int(end_month) < int(month)))
            _endpoint(final_year, end_month)  # Validate both endpoints.
            return _endpoint(year, month)

        single = re.fullmatch(r"(\d{4})(?:[-/. ](\d{1,2}|[a-z]+)(?:[-/. ](\d{1,2}))?)?", text)
        if single and (single[2] is None or single[2].isdigit() or single[2] in _MONTH_NUMBERS):
            return _endpoint(*single.groups())

        years = re.fullmatch(r"(\d{4})\s*[-/]\s*(\d{4})", text)
        if years:
            if int(years[2]) < int(years[1]):
                raise ValueError("reversed year range")
            _endpoint(years[2])
            return _endpoint(years[1])

        # ISO ranges explicitly provide both endpoints.
        iso_range = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s*(?:to|/)\s*(\d{4}-\d{2}-\d{2})", text)
        if iso_range:
            start, end = (date.fromisoformat(v) for v in iso_range.groups())
            if end < start:
                raise ValueError("reversed date range")
            return start

        days = re.fullmatch(r"(\d{4}) ([a-z]+) (\d{1,2})\s*-\s*(\d{1,2})", text)
        if days:
            year, month, day, end_day = days.groups()
            start = _endpoint(year, month, day)
            end = _endpoint(year, month, end_day)
            if end < start:
                raise ValueError("reversed day range")
            return start

        month_range = re.fullmatch(
            r"(\d{4}) ([a-z]+|\d{1,2})(?: (\d{1,2}))?\s*[-/]\s*"
            r"(?:(\d{4}) )?([a-z]+|\d{1,2})(?: (\d{1,4}))?",
            text,
        )
        if month_range and all(
            month.isdigit() or month in _MONTH_NUMBERS for month in (month_range[2], month_range[5])
        ):
            year, month, day, end_year, end_month, end_day = month_range.groups()
            # A repeated year is not a day: e.g. '2017 Jan-Feb 2017'.
            if end_day is not None and len(end_day) == 4:
                if end_day != (end_year or year):
                    raise ValueError("conflicting repeated year")
                end_day = None
            # With no starting day, a trailing day on a month range is ambiguous.
            # The starting month still determines the search date.
            if day is None:
                end_day = None
            start = _endpoint(year, month, day or "1")
            final_year = end_year or year
            if end_year is None and int(_month_number(end_month)) < int(_month_number(month)):
                # 'Dec-Jan' explicitly spans the year boundary.
                final_year = str(int(year) + 1)
            end = _endpoint(final_year, end_month, end_day)
            if end < start:
                raise ValueError("reversed month range")
            return start

        quarter = re.fullmatch(r"(\d{4}) ([1-4])(?:st|nd|rd|th)? quarter", text)
        if quarter:
            return _endpoint(quarter[1], str((int(quarter[2]) - 1) * 3 + 1))

        season = re.fullmatch(
            r"(\d{4}) (winter|spring|summer|fall|autumn)(?:\s*[-/]\s*"
            r"(?:(\d{4}) )?(winter|spring|summer|fall|autumn))?",
            text,
        )
        if season:
            start = _endpoint(season[1], str(_SEASON_MONTHS[season[2]]))
            if season[3] is not None and int(season[3]) < int(season[1]):
                raise ValueError("reversed season range")
            return start

        # Unknown descriptions retain only the earliest explicitly stated year.
        stated_years = re.findall(r"(?<!\d)\d{4}(?!\d)", text)
        if not stated_years:
            raise ValueError("no publication year")
        earliest_year = min(stated_years, key=int)
        result = _endpoint(earliest_year)
        logging.warning(
            "Using year-start bound %s for ambiguous publication date %r", result, value
        )
        return result
    except (ValueError, KeyError, OverflowError) as error:
        logging.warning("Cannot normalize publication date %r: %s", value, error)
        return None


def _month_number(value: str) -> int:
    """Resolve numeric, abbreviated, full, or explicitly supported foreign months."""
    return int(value) if value.isdigit() else _MONTH_NUMBERS[value]


def normalize_publication_dates(
    pubdate: str | date | None, epubdate: str | date | None = None
) -> date | None:
    """Use the earlier valid displayed/print or electronic publication date."""
    dates = [normalize_pubdate(value) for value in (pubdate, epubdate)]
    valid = [value for value in dates if value is not None]
    return min(valid) if valid else None


def parse_cutoff_date(value: str | None) -> date | None:
    """Validate an optional inclusive cutoff before fetching any documents."""
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("cutoff_date must use YYYY-MM-DD")
    return date.fromisoformat(value)
