"""Replay actual PubMed decisions; optionally repeat the REST calls live."""

import json
import os
import time
from datetime import date
from pathlib import Path
from unittest.mock import Mock
from urllib.request import urlopen

import pytest

from document_tools.clients import pubmed_metadata
from document_tools.clients.pubmed_dates import normalize_publication_dates

DATA = json.loads((Path(__file__).parent.parent / "data" / "pubmed_live_dates.json").read_text())
CHECKS = DATA["checks"]

# One representative record per format, with the closest observed boundary checks.
_BOUNDARIES = {
    "34345714": {"2019-12-31", "2020-01-01"},  # Year only.
    "6781820": {"1980-06-30", "1980-07-01"},  # Month only.
    "10316960": {"1980-03-31", "1980-04-01"},  # Spring.
    "10324124": {"1980-06-30", "1980-07-01"},  # Summer.
    "10318525": {"1980-09-30", "1980-10-01"},  # Fall.
    "10317146": {"1980-09-30", "1980-10-01"},  # Autumn alias.
    "10316937": {"1979-12-31", "1980-01-01"},  # Winter/year boundary.
    "10246895": {"1980-03-31", "1980-04-01"},  # Season range.
    "32489521": {"2019-12-31"},  # Earlier electronic date than displayed range.
    "32081210": {"2019-12-31"},  # Range starting in January, earlier electronic date.
}
REPRESENTATIVE_CHECKS = [
    record for record in CHECKS if record["cutoff"] in _BOUNDARIES.get(record["pmid"], set())
]


@pytest.mark.parametrize(
    "record",
    REPRESENTATIVE_CHECKS,
    ids=[f"{r['pmid']}-{r['cutoff']}" for r in REPRESENTATIVE_CHECKS],
)
def test_normalized_dates_match_recorded_pubmed_decisions(record):
    normalized = normalize_publication_dates(record["pubdate"], record["epubdate"])
    assert normalized is not None
    assert (normalized <= date.fromisoformat(record["cutoff"])) == record["pubmed_included"]


@pytest.fixture(scope="module")
def normalized_summaries():
    # Exercise the real ESummary normalization, not a simplified date-only parser.
    return pubmed_metadata._normalize_pubmed_metadata(DATA["summaries"])


@pytest.mark.parametrize(
    "record",
    REPRESENTATIVE_CHECKS,
    ids=[f"{r['pmid']}-{r['cutoff']}" for r in REPRESENTATIVE_CHECKS],
)
def test_metadata_ingestion_matches_recorded_pubmed_decisions(
    record, normalized_summaries, monkeypatch
):
    writer = Mock(return_value=len(normalized_summaries))
    monkeypatch.setattr(pubmed_metadata, "append_df_to_sql", writer)
    pubmed_metadata.add_metadata_to_db(Mock(), normalized_summaries)
    stored = writer.call_args.args[0].set_index("pmid")
    normalized = stored.loc[record["pmid"], "pubdate_search"]
    assert (normalized <= date.fromisoformat(record["cutoff"])) == record["pubmed_included"]


def test_snapshot_covers_all_live_records_and_incomplete_formats():
    assert len(CHECKS) == 205
    assert len({record["pmid"] for record in CHECKS}) == 20
    raw_dates = {record["pubdate"] for record in CHECKS}
    assert {
        "2020",
        "1980 Jul",
        "1980 Spring",
        "1980 Summer",
        "1980 Fall",
        "1980 Autumn",
        "1980 Winter",
        "1980 Spring-Summer",
        "2020 Apr-Jun",
    } <= raw_dates


@pytest.mark.skipif(
    os.environ.get("RUN_PUBMED_LIVE_TESTS") != "1",
    reason="Set RUN_PUBMED_LIVE_TESTS=1 to call NCBI",
)
def test_repeat_pubmed_rest_cutoffs_live():
    # Reuse each grouped PMID query once; do not submit a request for every row.
    by_url = {}
    for record in REPRESENTATIVE_CHECKS:
        by_url.setdefault(record["query_url"], []).append(record)
    for url, records in by_url.items():
        with urlopen(url, timeout=45) as response:
            payload = json.loads(response.read())
        result = payload["esearchresult"]
        assert not result.get("errorlist"), result
        observed = set(result["idlist"])
        for record in records:
            normalized = normalize_publication_dates(record["pubdate"], record["epubdate"])
            assert (record["pmid"] in observed) == (
                normalized <= date.fromisoformat(record["cutoff"])
            ), record
        # Stay below the public, unauthenticated NCBI request-rate limit.
        time.sleep(0.4)
