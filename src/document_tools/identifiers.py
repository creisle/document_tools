"""Normalize DOIs and resolve verified PubMed identifiers.

Successful mappings reuse ``article_metadata``. Missing mappings are not stored
as permanent misses; DOI searches expire in the existing HTTP cache after a week.

These are implementation helpers for the unified articles API. Callers normally
pass a DOI/PMID/PMCID directly to articles.get_abstracts rather than resolving it
first. Both resolvers accept an optional database connection and cached session;
owned connections are closed and caller-supplied connections remain open.
Normalization accepts bare DOIs, doi: prefixes, and resolver URLs, decodes URL
paths once, and preserves suffix punctuation. It validates syntax, not DOI
registration. Ambiguous DOI-to-PMID mappings remain lists of verified matches.
"""

import re
from typing import TYPE_CHECKING

from ._doi import normalize_doi
from .clients import pubmed_metadata
from .clients.ncbi import DEFAULT_SESSION
from .types import DbConnection

if TYPE_CHECKING:
    import requests_cache

__all__ = ["doi_to_pmids", "normalize_doi", "pmid_to_doi"]


def _row_doi(row: dict) -> str | None:
    try:
        return normalize_doi(row.get("doi"))
    except ValueError:
        return None


def _fetch_metadata(
    ids: list[str], conn: DbConnection, session: "requests_cache.CachedSession"
) -> list[dict]:
    raw = pubmed_metadata.get_pubmed_metadata(ids, raise_on_error=True, session=session)
    rows = pubmed_metadata._normalize_pubmed_metadata(raw, strict=False).to_dict("records")
    for row in rows:
        row["doi"] = _row_doi(row)
    if rows:
        pubmed_metadata.add_metadata_to_db(conn, rows)
    return rows


def doi_to_pmids(
    doi: str,
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
) -> list[str]:
    """Return every verified PMID for a DOI, or [] when none is found.

    Read cached metadata first, otherwise search PubMed and verify each result's
    DOI against the requested DOI. HTTP/API errors propagate, rather than being
    reported as absent mappings. Caller-supplied connections remain open.
    """
    normalized = normalize_doi(doi)
    if session is None:
        session = DEFAULT_SESSION
    db_conn = conn if conn is not None else pubmed_metadata.connect()
    try:
        if conn is None:
            pubmed_metadata.create_db_table(db_conn)
        rows = db_conn.execute(
            "SELECT pmid, doi FROM article_metadata WHERE doi = %s", [normalized]
        ).fetchall()
        matches = _matching_pmids(rows, normalized)
        if matches:
            return matches

        query_doi = normalized.replace("\\", "\\\\").replace('"', '\\"')
        ids = []
        start = 0
        while True:
            response = session.get(
                pubmed_metadata.ESEARCH_URL,
                params={
                    "db": "pubmed",
                    "term": f'"{query_doi}"[aid]',
                    "retmode": "json",
                    "retstart": start,
                    "retmax": 200,
                },
                expire_after=7 * 24 * 60 * 60,
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
            result = data.get("esearchresult", {})
            errors = result.get("errorlist", {})
            if data.get("error") or result.get("ERROR") or (set(errors) - {"phrasesnotfound"}):
                raise ValueError(f"PubMed DOI search failed: {data}")
            page = result["idlist"]
            ids.extend(page)
            start += len(page)
            if start >= int(result["count"]):
                break
            if not page:
                raise ValueError("PubMed DOI search returned an incomplete result page")
        if not ids:
            return []
        return _matching_pmids(
            _fetch_metadata(list(dict.fromkeys(ids)), db_conn, session), normalized
        )
    finally:
        if conn is None:
            db_conn.close()


def _matching_pmids(rows: list[dict], doi: str) -> list[str]:
    return sorted(
        {
            str(row["pmid"])
            for row in rows
            if str(row.get("pmid", "")).isdigit() and _row_doi(row) == doi
        },
        key=int,
    )


def pmid_to_doi(
    pmid: str,
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
) -> str | None:
    """Return a normalized DOI for a numeric PMID, or None if unavailable.

    Consult cached metadata first; fetch PubMed metadata when its DOI is missing.
    Caller-supplied connections remain open. HTTP/API errors propagate.
    """
    if not isinstance(pmid, str) or not re.fullmatch(r"[0-9]+", pmid):
        raise ValueError(f"Invalid PMID: {pmid!r}")
    if session is None:
        session = DEFAULT_SESSION
    db_conn = conn if conn is not None else pubmed_metadata.connect()
    try:
        if conn is None:
            pubmed_metadata.create_db_table(db_conn)
        rows = pubmed_metadata.get_metadata_from_db(db_conn, [pmid])
        for row in rows:
            if str(row["pmid"]) == pmid and (doi := _row_doi(row)):
                return doi
        for row in _fetch_metadata([pmid], db_conn, session):
            if str(row["pmid"]) == pmid:
                return _row_doi(row)
        return None
    finally:
        if conn is None:
            db_conn.close()
