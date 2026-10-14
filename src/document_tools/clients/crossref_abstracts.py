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

from datetime import UTC, datetime, timedelta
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
from ..parsers.crossref import parse_work
from ..types import CrossrefAbstract, CrossrefAbstractInput, DbConnection
from .crossref import fetch_works_from_api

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


def get_abstracts(
    dois: list[str],
    conn: DbConnection | None = None,
    strict: bool = False,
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
    """
    dois = list(dict.fromkeys(normalize_doi(doi) for doi in dois))
    if not dois:
        return pd.DataFrame(columns=RESULT_COLS)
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
        rows = _populate_formats(db_conn, available)
        result = pd.DataFrame.from_records(rows, columns=RESULT_COLS)
        result["source"] = "crossref"
        result["pmid"] = None
        result["pmcid"] = None
        return result
    finally:
        if conn is None:
            db_conn.close()
