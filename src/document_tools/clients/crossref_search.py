"""Relevance-ranked Crossref keyword searches returning normalized DOIs."""

import logging
from typing import TYPE_CHECKING, Literal

from ..db import connect
from ..db.crossref import cache_work_records, create_db_table
from ..identifiers import normalize_doi
from ..types import DbConnection
from ._crossref_http import WORKS_URL, _default_session, _request_options

if TYPE_CHECKING:
    import requests_cache

SEARCH_EXPIRY = 7 * 24 * 60 * 60

# Journals carrying oncology meeting supplements that may be absent from PubMed.
# This preset selects whole journals, not just supplements or non-PubMed items.
CANCER_JOURNAL_ISSNS: dict[str, dict[str, str]] = {
    "Cancer Research": {"print": "0008-5472", "online": "1538-7445"},
    "Molecular Cancer Therapeutics": {"print": "1535-7163", "online": "1538-8514"},
    "Clinical Cancer Research": {"print": "1078-0432", "online": "1557-3265"},
    "Journal of Clinical Oncology": {"print": "0732-183X", "online": "1527-7755"},
    "Annals of Oncology": {"print": "0923-7534", "online": "1569-8041"},
    "Cancer Immunology Research": {"print": "2326-6066", "online": "2326-6074"},
    "Blood": {"print": "0006-4971", "online": "1528-0020"},
    "HemaSphere": {"online": "2572-9241"},
    "Hematological Oncology": {"print": "0278-0232", "online": "1099-1069"},
    "Journal for ImmunoTherapy of Cancer": {"online": "2051-1426"},
    "Neuro-Oncology": {"print": "1522-8517", "online": "1523-5866"},
    "International Journal of Radiation Oncology, Biology, Physics": {
        "print": "0360-3016",
        "online": "1879-355X",
    },
}

_FilterValue = str | bool | list[str]


def _encode_filters(filters: dict[str, _FilterValue]) -> str:
    """Expand list values into repeated filters within one filter parameter."""
    parts = []
    for key, value in sorted(filters.items()):
        if isinstance(value, list):
            if not value or any(not isinstance(item, str) or not item for item in value):
                raise ValueError("Filter lists must contain nonempty strings")
            values = list(dict.fromkeys(value))
        else:
            values = [value]
        parts.extend(
            f"{key}:{str(item).lower() if isinstance(item, bool) else item}" for item in values
        )
    return ",".join(parts)


def _restrict_cancer_journals(filters: dict[str, _FilterValue]) -> None:
    """Apply the preset while preserving any narrower caller ISSN selection."""
    issns = list(
        dict.fromkeys(
            issn for journal in CANCER_JOURNAL_ISSNS.values() for issn in journal.values()
        )
    )
    if "issn" in filters:
        value = filters["issn"]
        selected = value if isinstance(value, list) else [value]
        if not selected or any(issn not in issns for issn in selected):
            raise ValueError("cancer_journals_only conflicts with the supplied ISSN filter")
    else:
        filters["issn"] = issns


def search_req(
    keyword: str,
    *,
    cursor: str = "*",
    rows: int = 1000,
    query_field: Literal["query", "query.title"] = "query",
    filters: dict[str, _FilterValue] | None = None,
    expire_after: int | None = SEARCH_EXPIRY,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
    conn: DbConnection | None = None,
) -> tuple[list[str], int, str | None]:
    """Fetch one search page: DOI list, total result count, next cursor.

    Cache work records from this page for subsequent abstract retrieval.
    Keywords are passed verbatim to Crossref's fuzzy search; PubMed Boolean
    syntax and field tags are not interpreted. query_field="query.title"
    restricts matching to article titles; "query" searches broadly.
    Filters use Crossref API names.
    """
    if not isinstance(keyword, str) or not keyword.strip():
        raise ValueError("keyword must be a nonempty string")
    if query_field not in {"query", "query.title"}:
        raise ValueError("Unsupported Crossref query field")
    if not isinstance(rows, int) or isinstance(rows, bool) or not 1 <= rows <= 1000:
        raise ValueError("rows must be an integer between 1 and 1000")
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("cursor must be a nonempty string")
    headers, params = _request_options(mailto=mailto, api_token=api_token)
    params.update(
        {
            query_field: keyword.strip(),
            "rows": rows,
            "cursor": cursor,
            "sort": "score",
            "order": "desc",
        }
    )
    if filters:
        params["filter"] = _encode_filters(filters)
    if session is None:
        # Search/list requests have a 1/s public limit (single-work requests: 5/s).
        session = _default_session(per_second=1)
    response = session.get(
        WORKS_URL,
        params=params,
        headers=headers,
        expire_after=expire_after,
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
        raise ValueError("Crossref returned an unsuccessful or unexpected search response")
    message = payload.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("items"), list):
        raise ValueError("Crossref returned a malformed search page")  # noqa: TRY004 -- invalid API payload
    total = message.get("total-results")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError("Crossref returned an invalid search result count")
    if any(not isinstance(item, dict) for item in message["items"]):
        raise ValueError("Crossref returned an invalid search item")
    dois = [normalize_doi(item.get("DOI")) for item in message["items"]]
    next_cursor = message.get("next-cursor")
    if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
        raise ValueError("Crossref returned an invalid search cursor")
    if message["items"]:
        db_conn = conn if conn is not None else connect()
        try:
            if conn is None:
                create_db_table(db_conn)
            cache_work_records(db_conn, message["items"])
        finally:
            if conn is None:
                db_conn.close()
    return dois, total, next_cursor


def crossref_keyword_search(
    keyword: str,
    max_citations: int | None = 1000,
    *,
    has_abstract: bool = True,
    cancer_journals_only: bool = False,
    query_field: Literal["query", "query.title"] = "query",
    filters: dict[str, _FilterValue] | None = None,
    page_size: int = 1000,
    expire_after: int | None = SEARCH_EXPIRY,
    session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    force_refresh: bool = False,
    conn: DbConnection | None = None,
) -> list[str]:
    """Return unique normalized DOI hits in Crossref relevance order.

    None retrieves all hits using cursor pagination. Zero returns no hits without
    an HTTP request. By default, results require a deposited abstract;
    ``has_abstract=False`` disables that default restriction.
    ``cancer_journals_only=True`` restricts journals to CANCER_JOURNAL_ISSNS;
    this does not specifically select supplements or exclude PubMed articles.
    Filters accept list values for repeated filters (e.g. several ISSNs).
    Set query_field="query.title" for title-only searches. Bibliographic
    querying is not supported by this client.
    Returned work metadata and deposited abstracts are cached per page, including
    hits beyond the requested cap on a final page. Subsequent unified abstract
    retrieval reuses these rows. Search never fetches individual works or resolves
    PMIDs. An optional conn is reused and left open.
    """
    if not isinstance(keyword, str) or not keyword.strip():
        raise ValueError("keyword must be a nonempty string")
    if max_citations is not None and (
        not isinstance(max_citations, int) or isinstance(max_citations, bool) or max_citations < 0
    ):
        raise ValueError("max_citations must be a nonnegative integer or None")
    if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 1000:
        raise ValueError("page_size must be an integer between 1 and 1000")
    if query_field not in {"query", "query.title"}:
        raise ValueError("Unsupported Crossref query field")
    if max_citations == 0:
        return []
    filters = dict(filters or {})
    if has_abstract:
        if "has-abstract" in filters and filters["has-abstract"] not in (True, "true"):
            raise ValueError("has_abstract conflicts with the has-abstract filter")
        filters["has-abstract"] = True
    if cancer_journals_only:
        _restrict_cancer_journals(filters)
    cursor = "*"
    results = []
    seen = set()
    fetched = 0
    rows = page_size if max_citations is None else min(page_size, max_citations)
    while True:
        page, total, next_cursor = search_req(
            keyword,
            cursor=cursor,
            rows=rows,
            query_field=query_field,
            filters=filters,
            expire_after=expire_after,
            session=session,
            mailto=mailto,
            api_token=api_token,
            force_refresh=force_refresh,
            conn=conn,
        )
        added = False
        for doi in page:
            if doi not in seen:
                seen.add(doi)
                results.append(doi)
                added = True
                if max_citations is not None and len(results) == max_citations:
                    return results
        fetched += len(page)
        if len(page) < rows or fetched >= total:
            return results
        if not next_cursor:
            raise ValueError("Crossref returned an incomplete search without a next cursor")
        if not added:
            raise ValueError("Crossref search pagination made no progress")
        # Crossref may reuse a cursor value across successive pages.
        cursor = next_cursor
