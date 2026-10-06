from __future__ import annotations

from pathlib import Path

from document_tools.clients.pubmed_metadata import (
    ESUMMARY_URL,
    _get_pubmed_metadata,
    _normalize_pubmed_metadata,
)
from document_tools.clients.pubmed_search import esearch_req
from document_tools.clients.pubmed_metadata import ESEARCH_URL

from .helpers import RecordedSession

DATA = Path(__file__).parent / "data" / "api"


def test_esearch_req_from_recorded_pubmed_response():
    session = RecordedSession(DATA / "pubmed_esearch_leiomyosarcoma_genomics.json")
    search_params = {
        "db": "pubmed",
        "term": "leiomyosarcoma AND genomics",
        "retmode": "json",
        "sort": "relevance",
    }

    ids, count = esearch_req(
        search_params, retstart=0, retmax=5, expire_after=None, session=session
    )

    assert ids == ["36788080", "29100075", "36969049", "36114030", "37143137"]
    assert count == "695"
    assert session.calls == [
        {
            "url": ESEARCH_URL,
            "params": {"retstart": 0, "retmax": 5, **search_params},
            "kwargs": {"expire_after": None},
        }
    ]


def test_pubmed_esummary_and_normalization_from_recorded_response():
    session = RecordedSession(DATA / "pubmed_esummary_42561022_32897884_31971751.json")
    requested = ["42561022", "32897884", "31971751"]

    raw = _get_pubmed_metadata(requested, session=session, quiet=True)

    assert {record["uid"] for record in raw} == set(requested)
    assert len(session.calls) == 1
    assert session.calls[0]["url"] == ESUMMARY_URL
    assert session.calls[0]["params"]["db"] == "pubmed"
    assert set(session.calls[0]["params"]["id"].split(",")) == set(requested)
    assert session.calls[0]["params"]["retmode"] == "json"

    normalized = _normalize_pubmed_metadata(raw)
    by_pmid = normalized.set_index("pmid")

    assert set(by_pmid.index) == set(requested)
    assert by_pmid.loc["42561022", "doi"] == "10.1073/pnas.2526551123"
    assert by_pmid.loc["42561022", "pmcid"] == "PMC13462832"
    assert by_pmid.loc["42561022", "journal"] == "Proc Natl Acad Sci U S A"
    assert "Polymerase" in by_pmid.loc["42561022", "title"]
    assert by_pmid.loc["42561022", "pubtype"] == "Journal Article"
