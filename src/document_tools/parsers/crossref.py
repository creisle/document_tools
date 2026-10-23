"""Convert Crossref work metadata into stored abstract records."""

import json
from datetime import date

from ..identifiers import normalize_doi
from ..types import CrossrefAbstractInput


def _first_text(record: dict, key: str) -> str | None:
    values = record.get(key) or []
    return values[0] if values and isinstance(values[0], str) else None


def _publication_date(record: dict) -> str | None:
    for key in ("published", "published-print", "published-online", "issued"):
        parts = (record.get(key) or {}).get("date-parts") or []
        if parts and parts[0]:
            values = parts[0]
            return "-".join(
                str(value) if i == 0 else f"{value:02d}" for i, value in enumerate(values)
            )
    return None


def publication_date_search(record: dict) -> date | None:
    """Use earliest print/online date; fall back to issued, then published."""
    dates = {}
    for key in ("published-print", "published-online", "issued", "published"):
        parts = (record.get(key) or {}).get("date-parts") or []
        values = parts[0] if parts else []
        if not isinstance(values, list) or not 1 <= len(values) <= 3:
            continue
        if any(type(value) is not int for value in values):
            continue
        try:
            dates[key] = date(*(values + [1] * (3 - len(values))))
        except ValueError:
            continue
    primary = [dates[key] for key in ("published-print", "published-online") if key in dates]
    return min(primary) if primary else dates.get("issued", dates.get("published"))


def parse_work(record: dict) -> CrossrefAbstractInput:
    """Keep deposited JATS unchanged and retain the complete original metadata.

    Missing/blank abstracts become None. Conversion and citation cleanup belong
    to biomed_article_converter, using its ``crossref`` source.
    """
    abstract = record.get("abstract")
    if abstract is not None and not isinstance(abstract, str):
        raise ValueError("Crossref abstract must be a JATS XML string")
    return {
        "doi": normalize_doi(record.get("DOI")),
        "xml": abstract if abstract and abstract.strip() else None,
        "md": None,
        "text": None,
        "title": _first_text(record, "title"),
        "journal": _first_text(record, "container-title"),
        "pubdate": _publication_date(record),
        "pubtype": record.get("type"),
        "json_data": json.dumps(record, ensure_ascii=False),
    }
