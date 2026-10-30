from __future__ import annotations

from pathlib import Path

import pytest

from document_tools.clients.pubmed import EFETCH_URL, fetch_abstracts_from_api
from tests.helpers import RecordedSession

DATA = Path(__file__).parent.parent / "data" / "api"


def test_fetch_abstracts_from_recorded_pubmed_response():
    session = RecordedSession(DATA / "pubmed_efetch_abstracts.xml")
    pmids = ["42561022", "32897884", "31971751"]

    result = fetch_abstracts_from_api(pmids, session=session)

    assert set(result) == set(pmids)
    assert "Polymerase" in result["42561022"]
    assert "<PubmedBookArticle" in result["31971751"]
    assert session.calls == [
        {"url": EFETCH_URL, "params": {"db": "pubmed", "id": ",".join(pmids)}, "kwargs": {}}
    ]


def test_fetch_abstracts_rejects_pmcids_before_request():
    session = RecordedSession(DATA / "pubmed_efetch_abstracts.xml")

    with pytest.raises(AssertionError):
        fetch_abstracts_from_api(["PMC123"], session=session)

    assert session.calls == []
