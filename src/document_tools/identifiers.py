"""Normalize DOIs and resolve verified PubMed identifiers.

Successful mappings reuse ``article_metadata``. Missing mappings are not stored
as permanent misses; confirmed misses expire after seven days by default.
Batch searches also reuse the HTTP cache. Expired misses bypass the HTTP cache.

These are implementation helpers for the unified articles API. Callers normally
pass a DOI/PMID/PMCID directly to articles.get_abstracts rather than resolving it
first. Resolvers accept an optional database connection and cached session;
owned connections are closed and caller-supplied connections remain open.
Normalization accepts bare DOIs, doi: prefixes, and resolver URLs, decodes URL
paths once, and preserves suffix punctuation. It validates syntax, not DOI
registration. Ambiguous DOI-to-PMID mappings remain lists of verified matches.
"""

import logging
import re
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from ._doi import normalize_doi
from .clients import pubmed_metadata
from .clients.ncbi import DEFAULT_SESSION
from .db.pubmed_doi_misses import delete_misses, get_miss_status, save_misses
from .types import DbConnection

if TYPE_CHECKING:
    import requests_cache

__all__ = ["doi_to_pmids", "dois_to_pmids", "normalize_doi", "pmid_to_doi", "pmids_to_dois"]


def _row_doi(row: dict) -> str | None:
    try:
        return normalize_doi(row.get("doi"))
    except ValueError:
        return None


def _fetch_metadata(
    ids: list[str],
    conn: DbConnection,
    session: "requests_cache.CachedSession",
    *,
    force_refresh: bool = False,
    cache_results: bool = True,
) -> list[dict]:
    options = {"force_refresh": True} if force_refresh else {}
    raw = pubmed_metadata.get_pubmed_metadata(ids, raise_on_error=True, session=session, **options)
    rows = pubmed_metadata._normalize_pubmed_metadata(raw, strict=False).to_dict("records")
    for row in rows:
        row["doi"] = _row_doi(row)
    if rows and cache_results:
        pubmed_metadata.add_metadata_to_db(conn, rows)
    return rows


def _group_pmids_by_doi(rows: list[dict], dois: list[str]) -> dict[str, list[str]]:
    """Verify rows and retain all unique numeric PMID matches per DOI."""
    matches = {doi: set() for doi in dois}
    for row in rows:
        doi = _row_doi(row)
        pmid = str(row.get("pmid", ""))
        if doi in matches and pmid.isdigit():
            matches[doi].add(pmid)
    return {doi: sorted(pmids, key=int) for doi, pmids in matches.items()}


def _search_doi_batch(
    dois: list[str], session: "requests_cache.CachedSession", *, force_refresh: bool = False
) -> list[str]:
    """Search an OR query, paging every candidate PMID before verification."""
    terms = [doi.replace("\\", "\\\\").replace('"', '\\"') for doi in dois]
    term = " OR ".join(f'"{doi}"[aid]' for doi in terms)
    ids = []
    seen = set()
    start = 0
    while True:
        params = {
            "db": "pubmed",
            "term": term,
            "retmode": "json",
            "retstart": start,
            "retmax": 1000,
        }
        options = {"expire_after": 7 * 24 * 60 * 60, "timeout": 30}
        if force_refresh:
            options["force_refresh"] = True
        # Long DOI lists use POST rather than exceeding URL length limits.
        if len(urlencode(params)) > 7000:
            response = session.post(pubmed_metadata.ESEARCH_URL, data=params, **options)
        else:
            response = session.get(pubmed_metadata.ESEARCH_URL, params=params, **options)
        if not getattr(response, "from_cache", False):
            logging.info("%s %s", response.request.method, response.url)
        response.raise_for_status()
        data = response.json()
        result = data.get("esearchresult", {})
        errors = result.get("errorlist", {})
        if data.get("error") or result.get("ERROR") or (set(errors) - {"phrasesnotfound"}):
            raise ValueError(f"PubMed DOI search failed: {data}")
        page = result.get("idlist")
        try:
            count = int(result["count"])
        except (KeyError, TypeError, ValueError) as err:
            raise ValueError("PubMed DOI search returned an invalid count") from err
        if count < 0 or count > 10000:
            raise ValueError("PubMed DOI search count exceeds the supported 10,000-result limit")
        if not isinstance(page, list) or any(
            not isinstance(pmid, str) or not pmid.isdigit() for pmid in page
        ):
            raise ValueError("PubMed DOI search returned invalid PMID results")
        if (
            start + len(page) > count
            or any(pmid in seen for pmid in page)
            or len(set(page)) != len(page)
        ):
            raise ValueError("PubMed DOI search returned inconsistent results")
        ids.extend(page)
        seen.update(page)
        start += len(page)
        if start >= count:
            return ids
        if not page:
            raise ValueError("PubMed DOI search returned an incomplete result page")


def dois_to_pmids(
    dois: list[str],
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
    search_batch_size: int = 50,
    expiry_days: int = 7,
    force_refresh: bool = False,
    cache_results: bool = True,
) -> dict[str, list[str]]:
    """Resolve normalized DOIs in batches, verifying every metadata match.

    Read the indexed local table in chunks of 200. Search only cache misses in
    OR queries of up to search_batch_size DOIs, then retrieve all candidate
    metadata using the client's existing PMID batches. Include [] for misses;
    preserve DOI input order and all verified PMID matches. No permanent
    negative mappings are stored. Confirmed misses use a per-DOI
    cache with expiry_days TTL. Zero disables it; force_refresh bypasses misses
    and their HTTP cache. Positive metadata matches still take precedence.
    Caller-supplied connections stay open. Set cache_results=False to avoid
    persisting metadata or DOI miss-cache changes while resolving identifiers.
    """
    if (
        not isinstance(search_batch_size, int)
        or isinstance(search_batch_size, bool)
        or not 1 <= search_batch_size <= 1000
    ):
        raise ValueError("search_batch_size must be an integer between 1 and 1000")
    if not isinstance(expiry_days, int) or isinstance(expiry_days, bool) or expiry_days < 0:
        raise ValueError("expiry_days must be a nonnegative integer")
    normalized = list(dict.fromkeys(normalize_doi(doi) for doi in dois))
    if not normalized:
        return {}
    if session is None:
        session = DEFAULT_SESSION
    db_conn = conn if conn is not None else pubmed_metadata.connect()
    try:
        if conn is None:
            pubmed_metadata.create_db_table(db_conn)
        rows = []
        for start in range(0, len(normalized), 200):
            chunk = normalized[start : start + 200]
            placeholders = ", ".join(["%s"] * len(chunk))
            rows.extend(
                db_conn.execute(
                    f"SELECT pmid, doi FROM article_metadata WHERE doi IN ({placeholders})",  # noqa: S608 -- generated placeholders only
                    chunk,
                ).fetchall()
            )
        matches = _group_pmids_by_doi(rows, normalized)
        missing = [doi for doi, pmids in matches.items() if not pmids]
        status = (
            get_miss_status(db_conn, missing, expiry_days)
            if missing and expiry_days and not force_refresh
            else {}
        )
        pending = [
            doi for doi in missing if force_refresh or expiry_days == 0 or not status.get(doi)
        ]
        expired = {doi for doi, fresh in status.items() if not fresh}
        ids = []
        confirmed_empty = []
        for start in range(0, len(pending), search_batch_size):
            batch = pending[start : start + search_batch_size]
            refresh = force_refresh or expiry_days == 0 or bool(expired.intersection(batch))
            candidates = _search_doi_batch(batch, session, force_refresh=refresh)
            ids.extend(candidates)
            if not candidates:
                confirmed_empty.extend(batch)
        if ids:
            unique_ids = list(dict.fromkeys(ids))
            refresh = force_refresh or expiry_days == 0 or bool(expired.intersection(pending))
            options = {"force_refresh": True} if refresh else {}
            if not cache_results:
                options["cache_results"] = False
            metadata = _fetch_metadata(unique_ids, db_conn, session, **options)
            matches.update(_group_pmids_by_doi(metadata, pending))
            # Missing/unverifiable metadata cannot establish a negative mapping.
            verified_ids = {str(row.get("pmid")) for row in metadata if _row_doi(row)}
            if set(unique_ids) <= verified_ids:
                confirmed_empty = [doi for doi in pending if not matches[doi]]
        positives = [doi for doi in pending if matches[doi]]
        if positives and cache_results:
            delete_misses(db_conn, positives)
        if expiry_days and confirmed_empty and cache_results:
            save_misses(db_conn, confirmed_empty)
        return matches
    finally:
        if conn is None:
            db_conn.close()


def doi_to_pmids(
    doi: str,
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
    expiry_days: int = 7,
    force_refresh: bool = False,
    cache_results: bool = True,
) -> list[str]:
    """Resolve one DOI using the shared batched resolver."""
    normalized = normalize_doi(doi)
    return dois_to_pmids(
        [normalized],
        conn,
        session=session,
        expiry_days=expiry_days,
        force_refresh=force_refresh,
        cache_results=cache_results,
    )[normalized]


def pmids_to_dois(
    pmids: list[str],
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
) -> dict[str, str | None]:
    """Resolve PMID-to-DOI mappings with batched reads and metadata fetches."""
    for pmid in pmids:
        if not isinstance(pmid, str) or not re.fullmatch(r"[0-9]+", pmid):
            raise ValueError(f"Invalid PMID: {pmid!r}")
    pmids = list(dict.fromkeys(pmids))
    if not pmids:
        return {}
    if session is None:
        session = DEFAULT_SESSION
    db_conn = conn if conn is not None else pubmed_metadata.connect()
    try:
        if conn is None:
            pubmed_metadata.create_db_table(db_conn)
        matches = {pmid: None for pmid in pmids}
        for row in pubmed_metadata.get_metadata_from_db(db_conn, pmids):
            pmid = str(row.get("pmid", ""))
            if pmid in matches and (doi := _row_doi(row)):
                matches[pmid] = doi
        pending = [pmid for pmid, doi in matches.items() if doi is None]
        if pending:
            pending_set = set(pending)
            for row in _fetch_metadata(pending, db_conn, session):
                pmid = str(row.get("pmid", ""))
                if pmid in pending_set:
                    matches[pmid] = _row_doi(row)
        return matches
    finally:
        if conn is None:
            db_conn.close()


def pmid_to_doi(
    pmid: str,
    conn: DbConnection | None = None,
    *,
    session: "requests_cache.CachedSession | None" = None,
) -> str | None:
    """Resolve one PMID using the shared batched resolver."""
    return pmids_to_dois([pmid], conn, session=session)[pmid]
