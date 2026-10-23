"""DOI-keyed persistence and conversion for Crossref abstracts.

This source-specific implementation backs articles.get_abstracts. The table
stores deposited JATS unchanged, lazily derived Markdown/plain text, bibliographic
metadata, serialized original JSON, and an update timestamp. XML is nullable so
works without abstracts can be cached until expiry (seven days by default).
Refresh clears derived formats; the converter owns citation cleanup. Full raw
metadata is kept here rather than the PMID-required article_metadata table.

get_abstracts accepts a cached session, mailto/api_token overrides, force_refresh,
and expiry_days. None uses configured credentials; empty strings disable them.
It emits source=crossref and nullable PMID/PMCID fields, which the unified API
fills only when mappings are unambiguous. Source row IDs are table-scoped.
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pandas as pd
from biomed_article_converter import convert_format

from ..db import connect
from ..db.crossref import (
    TABLE_INPUT_COLS,
    add_abstracts_to_db,
    cache_work_records,
    create_db_table,
    get_abstracts_from_db,
)
from ..identifiers import normalize_doi
from ..parsers.crossref import parse_work, publication_date_search
from ..types import CrossrefAbstract, CrossrefAbstractInput, DbConnection
from .crossref import fetch_works_from_api
from .pubmed_dates import normalize_pubdate, parse_cutoff_date

__all__ = [
    "add_abstracts_to_db",
    "cache_work_records",
    "create_db_table",
    "get_abstracts",
    "get_abstracts_from_db",
    "load_abstracts_from_api",
]

if TYPE_CHECKING:
    import requests_cache

RESULT_COLS = ["id", *TABLE_INPUT_COLS, "last_updated_at", "source", "pmid", "pmcid"]


def load_abstracts_from_api(
    conn: DbConnection,
    dois: list[str],
    *,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
    expiry_days: int = 7,
) -> None:
    """Fetch missing/stale work records, caching missing abstracts too.

    Missing works are cached only by the HTTP session (as omitted batch items
    or singleton 404 responses). Errors propagate.
    Refresh replaces derived formats so changed XML is converted again.
    """
    if expiry_days < 0:
        raise ValueError("expiry_days must be nonnegative")
    dois = list(dict.fromkeys(normalize_doi(doi) for doi in dois))
    current = {row["doi"]: row for row in get_abstracts_from_db(conn, dois)}
    cutoff = datetime.now(UTC) - timedelta(days=expiry_days)
    pending = []
    stale = False
    for doi in dois:
        row = current.get(doi)
        timestamp = pd.to_datetime(row["last_updated_at"], utc=True) if row else None
        expired = row is not None and (pd.isna(timestamp) or timestamp <= cutoff)
        if force_refresh or row is None or expired:
            pending.append(doi)
            stale = stale or expired
    if not pending:
        return
    records = fetch_works_from_api(
        pending,
        session=session,
        mailto=mailto,
        api_token=api_token,
        force_refresh=force_refresh or stale,
    )
    if records:
        add_abstracts_to_db(conn, [parse_work(record) for record in records.values()])


def _populate_formats(
    conn: DbConnection, documents: list[CrossrefAbstract]
) -> list[CrossrefAbstract]:
    changed = []
    for document in documents:
        if document["xml"] is None:
            continue
        updated = False
        for key, output_format in (("text", "txt"), ("md", "md")):
            if document.get(key) is None:
                document[key] = convert_format(
                    "xml", output_format, document["xml"], source_type="crossref"
                )
                updated = True
        if updated:
            changed.append(
                cast(CrossrefAbstractInput, {key: document[key] for key in TABLE_INPUT_COLS})
            )
    if changed:
        add_abstracts_to_db(conn, changed)
    return documents


def normalized_publication_date(document: dict) -> date | None:
    """Derive the earliest publication date from the cached Crossref JSON."""
    raw = document.get("json_data")
    try:
        record = json.loads(raw) if raw else {}
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid stored Crossref JSON for DOI {document.get('doi')}") from error
    if not isinstance(record, dict):
        raise ValueError(f"Invalid stored Crossref JSON for DOI {document.get('doi')}")
    normalized = publication_date_search(record)
    return normalized if normalized is not None else normalize_pubdate(document.get("pubdate"))


def get_abstracts(
    dois: list[str],
    conn: DbConnection | None = None,
    strict: bool = False,
    cutoff_date: str | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
    expiry_days: int = 7,
) -> pd.DataFrame:
    """Return Crossref abstracts in unique normalized DOI input order.

    Omit works without abstracts; strict=True raises for missing works/abstracts.
    PMID and PMCID are nullable placeholders, resolved separately when needed.
    cutoff_date is inclusive. Excluded future works do not count as missing in
    strict mode; unavailable publication dates raise when filtering is requested.
    """
    cutoff = parse_cutoff_date(cutoff_date)
    columns = [*RESULT_COLS, "pubdate_search"] if cutoff is not None else RESULT_COLS
    dois = list(dict.fromkeys(normalize_doi(doi) for doi in dois))
    if not dois:
        return pd.DataFrame(columns=columns)
    db_conn = conn if conn is not None else connect()
    try:
        if conn is None:
            create_db_table(db_conn)
        load_abstracts_from_api(
            db_conn,
            dois,
            session=session,
            mailto=mailto,
            api_token=api_token,
            force_refresh=force_refresh,
            expiry_days=expiry_days,
        )
        rows = get_abstracts_from_db(db_conn, dois)
        available = [row for row in rows if row["xml"] is not None]
        missing = set(dois) - {row["doi"] for row in available}
        if strict and missing:
            raise ValueError(f"Crossref abstracts unavailable for: {sorted(missing)}")
        if cutoff is not None:
            dated = []
            for document in available:
                normalized = normalized_publication_date(document)
                if normalized is None:
                    raise ValueError(f"Missing publication date for Crossref DOI {document['doi']}")
                if normalized <= cutoff:
                    dated.append({**document, "pubdate_search": normalized})
            available = dated
        rows = _populate_formats(db_conn, available)
        result = pd.DataFrame.from_records(rows, columns=columns)
        result["source"] = "crossref"
        result["pmid"] = None
        result["pmcid"] = None
        return result
    finally:
        if conn is None:
            db_conn.close()
