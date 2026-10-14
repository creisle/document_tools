"""Crossref REST API client for DOI metadata and deposited JATS abstracts.

Internal singleton sessions reuse the package cache/adapter factory: 5 requests
per second for work lookups, 1 per second for search/list requests. Adapter
retries are inherited from setup_cached_session. Only HTTP 200/404 responses are
cacheable, with seven-day expiry. Token and mailto are redacted and omitted from
cache keys so public metadata can be reused across users. Custom cached sessions
must configure these exclusions and their own adapter limits/retries.

Identification uses CrossrefConfig defaults; per-call values override them.
The Metadata Plus token is sent as Crossref-Plus-API-Token: Bearer <token>, never
as a query parameter. No anonymous retry occurs after authentication failure.
"""

import logging
from typing import TYPE_CHECKING
from urllib.parse import quote

from ..identifiers import normalize_doi
from ._crossref_http import API_EXPIRY, WORKS_URL, _default_session, _request_options
from .crossref_search import CANCER_JOURNAL_ISSNS, crossref_keyword_search, search_req

if TYPE_CHECKING:
    import requests_cache


__all__ = [
    "CANCER_JOURNAL_ISSNS",
    "crossref_keyword_search",
    "fetch_works_from_api",
    "get_work",
    "search_req",
]


def get_work(
    doi: str,
    *,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
) -> dict | None:
    """Fetch one work by DOI. Return None for 404; use shared adapter retries.

    Use a separate cached session with the package's configured cache backend. Optional
    ``mailto`` identifies the caller to Crossref's polite pool. The API returns
    JSON metadata whose optional ``abstract`` field contains the JATS XML.
    ``api_token`` supplies a Metadata Plus token. None uses configured defaults;
    an empty string disables the configured token or email for this call.
    """
    doi = normalize_doi(doi)
    headers, params = _request_options(mailto=mailto, api_token=api_token)
    if session is None:
        session = _default_session()
    response = session.get(
        f"{WORKS_URL}/{quote(doi, safe='')}",
        params=params,
        headers=headers,
        expire_after=API_EXPIRY,
        force_refresh=force_refresh,
        timeout=30,
        allow_redirects=False,
    )
    if not getattr(response, "from_cache", False):
        logging.info("GET %s", response.url)
    if 300 <= response.status_code < 400:
        raise ValueError("Unexpected Crossref redirect; request not followed")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "ok" or payload.get("message-type") != "work":
        raise ValueError("Crossref returned an unsuccessful or unexpected work response")
    record = payload.get("message")
    if not isinstance(record, dict) or normalize_doi(record.get("DOI")) != doi:
        raise ValueError("Crossref returned a record with a missing or mismatched DOI")
    return record


def _get_work_batch(
    dois: list[str],
    *,
    session: "requests_cache.CachedSession | None",
    mailto: str | None,
    api_token: str | None,
    force_refresh: bool,
) -> dict[str, dict]:
    """Fetch a normalized DOI batch and validate exact, complete results."""
    if len(dois) == 1:
        record = get_work(
            dois[0],
            session=session,
            mailto=mailto,
            api_token=api_token,
            force_refresh=force_refresh,
        )
        return {dois[0]: record} if record is not None else {}
    headers, params = _request_options(mailto=mailto, api_token=api_token)
    params.update({"filter": ",".join(f"doi:{doi}" for doi in dois), "rows": len(dois)})
    if session is None:
        session = _default_session(per_second=1)
    response = session.get(
        WORKS_URL,
        params=params,
        headers=headers,
        expire_after=API_EXPIRY,
        force_refresh=force_refresh,
        timeout=30,
        allow_redirects=False,
    )
    if not getattr(response, "from_cache", False):
        logging.info("GET %s", response.url)
    if 300 <= response.status_code < 400:
        raise ValueError("Unexpected Crossref redirect; request not followed")
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "ok" or payload.get("message-type") != "work-list":
        raise ValueError("Crossref returned an unsuccessful or unexpected batch response")
    message = payload.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("items"), list):
        raise ValueError("Crossref returned a malformed batch response")  # noqa: TRY004
    records = {}
    requested = set(dois)
    for record in message["items"]:
        if not isinstance(record, dict):
            raise ValueError("Crossref returned an invalid batch item")  # noqa: TRY004
        doi = normalize_doi(record.get("DOI"))
        if doi not in requested or doi in records:
            raise ValueError("Crossref returned an unexpected or duplicate DOI")
        records[doi] = record
    total = message.get("total-results")
    if not isinstance(total, int) or isinstance(total, bool) or total != len(records):
        raise ValueError("Crossref returned an invalid or incomplete batch result count")
    return records


def fetch_works_from_api(
    dois: list[str],
    *,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
    batch_size: int = 50,
) -> dict[str, dict]:
    """Fetch unique normalized DOIs in input order, omitting missing works.

    Use list requests for batches of up to ``batch_size`` DOIs (default 50,
    maximum 1000). Singleton batches and DOIs containing commas use get_work:
    commas cannot be represented safely in Crossref's comma-delimited filters.
    Full metadata, including deposited abstracts, is returned. HTTP caching is
    per batch; the abstract layer separately caches records by DOI in the DB.
    Custom sessions must respect the list-request rate limit too.
    """
    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not 1 <= batch_size <= 1000
    ):
        raise ValueError("batch_size must be an integer between 1 and 1000")
    normalized = list(dict.fromkeys(normalize_doi(doi) for doi in dois))
    result = {}
    for start in range(0, len(normalized), batch_size):
        batch = normalized[start : start + batch_size]
        filterable = [doi for doi in batch if "," not in doi]
        if filterable:
            result.update(
                _get_work_batch(
                    filterable,
                    session=session,
                    mailto=mailto,
                    api_token=api_token,
                    force_refresh=force_refresh,
                )
            )
        for doi in batch:
            if "," in doi:
                record = get_work(
                    doi,
                    session=session,
                    mailto=mailto,
                    api_token=api_token,
                    force_refresh=force_refresh,
                )
                if record is not None:
                    result[doi] = record
    return {doi: result[doi] for doi in normalized if doi in result}
