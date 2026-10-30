import logging
import re
from typing import Literal

import requests
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS

from .ncbi import DEFAULT_SESSION
from .pubmed_metadata import ESEARCH_URL

SEARCH_EXPIRY = 60 * 60 * 24 * 7
STOP_WORDS = set(ENGLISH_STOP_WORDS)

"""
"/projects/creisle_prj/git/document_manager/src/document_tools/clients/pubmed_search.py", line 48, in esearch_req
    return data["esearchresult"]["idlist"], data["esearchresult"]["count"]  # pyright: ignore[reportPossiblyUnboundVariable]
           ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^
KeyError: 'idlist'

"""


def esearch_req(
    search_params,
    retstart: int,
    retmax: int,
    expire_after: int | None = SEARCH_EXPIRY,
    session=DEFAULT_SESSION,
) -> tuple[list[str], int]:

    params = {"retstart": retstart, "retmax": retmax}
    params.update(search_params)
    resp = session.get(
        ESEARCH_URL,
        params=params,
        expire_after=expire_after,  # pyright: ignore[reportCallIssue]
    )
    if not resp.from_cache:
        logging.info(f"GET {resp.url}")
    resp.raise_for_status()
    error = False
    try:
        data = resp.json()
        if (
            not isinstance(data["esearchresult"], dict)
            or set(data["esearchresult"]) == {"ERROR"}
            or "idlist" not in data["esearchresult"]
            or "count" not in data["esearchresult"]
        ):
            logging.warning(f"server esearch response error: {data['esearchresult']}")
            error = True
    except requests.exceptions.JSONDecodeError as err:
        logging.warning(f"{err}: {resp.text!r}")
        error = str(err) or "error"

    if error:
        resp = session.get(ESEARCH_URL, params=params, force_refresh=True)  # type: ignore
        resp.raise_for_status()
        data = resp.json()

    return data["esearchresult"]["idlist"], data["esearchresult"]["count"]  # pyright: ignore[reportPossiblyUnboundVariable]


def pubmed_keyword_search(
    keyword: str,
    max_citations: int | None = 1000,
    year_filter: Literal[1, 5, 10] | None = None,
    is_search: bool = False,
    cutoff_date: str | None = None,
    expire_after: int | None = SEARCH_EXPIRY,
) -> list[str]:
    """
    Given a keyword search, return a list of PMIDS up to max_citations

    Args:
        cutoff_date: do not include anything published after this date
        year_filter: if specifies should be publications for the last X years, if a cutoff date is given this will be relative to the cutoff date
    """
    if cutoff_date:
        m = re.match(r"^\d{4}-\d\d?-\d\d?$", cutoff_date)
        assert m, f"cutoff_date must follow tine YYYY-MM-DD pattern. Found: {cutoff_date}"
    if not keyword or not isinstance(keyword, str):
        raise ValueError(f"invalid keyword: {keyword!r}")
    results = []
    index = 0
    total_records = None
    if is_search:
        query_terms = keyword
    else:
        keywords = [k for k in keyword.split(" ") if k not in STOP_WORDS]
        assert keywords
        query_terms = " AND ".join(keywords)

    if year_filter is not None:
        assert year_filter in [1, 5, 10]
        if cutoff_date:
            year, month, day = cutoff_date.split("-")
            start_date = f"{int(year) - year_filter}/{month}/{day}"
            query_terms += f" AND ({start_date}:{year}/{month}/{day}[pdat])"
        else:
            query_terms += f" AND (y_{year_filter}[Filter])"
    elif cutoff_date:
        year, month, day = cutoff_date.split("-")
        month = month.lstrip("0")
        day = day.lstrip("0")
        # start date here is the default when you don't give one (from pubmed UI)
        query_terms += f" AND (1000/1/1:{year}/{month}/{day}[pdat])"

    logging.debug(f"querying pubmed: term={query_terms}")

    while total_records is None or (
        (max_citations is None or len(results) < max_citations) and len(results) < total_records
    ):
        search_params = {
            "db": "pubmed",
            "term": query_terms,
            "retmode": "json",
            "retstart": index,
            "retmax": min([1000, max_citations or 1000]),
            "sort": "relevance",
        }

        records, pmid_count = esearch_req(
            search_params,
            retstart=index,
            retmax=min([1000, max_citations or 1000]),
            expire_after=expire_after,  # pyright: ignore[reportCallIssue]
        )

        if total_records is None:
            total_records = int(pmid_count)
            if max_citations is None:
                max_citations = total_records
        index += len(records)
        results.extend(records)

    return results
