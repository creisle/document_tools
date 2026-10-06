import json
from pathlib import Path

import pytest
import requests

from document_tools.clients.litvar import get_publications_related_to_variant

DATA = Path(__file__).parent / "data" / "api"


class FixtureResponse:
    def __init__(self, path: Path, status_code: int = 200):
        self.path = path
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} response")

    def json(self):
        return json.loads(self.path.read_text())


class LitVarFixtureSession:
    def __init__(self, *, error: bool = False):
        self.error = error
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            return FixtureResponse(DATA / "litvar_error.json", status_code=503)
        if url.endswith("/autocomplete"):
            return FixtureResponse(DATA / "litvar_BRAF_V600E_autocomplete.json")
        if url.endswith("/get/litvar%40rs113488022%23%23/publications"):
            return FixtureResponse(DATA / "litvar_BRAF_V600E_publications.json")
        raise AssertionError(f"unexpected URL: {url}")


def test_braf_v600e_returns_publications_from_recorded_response():
    session = LitVarFixtureSession()

    pmids = get_publications_related_to_variant("BRAF V600E", session=session)

    assert pmids is not None
    assert len(pmids) >= 1
    assert 32768003 in pmids
    assert session.calls[0][1]["params"] == {"query": "BRAF V600E"}


def test_litvar_http_error_is_raised_from_recorded_response():
    session = LitVarFixtureSession(error=True)

    with pytest.raises(requests.HTTPError):
        get_publications_related_to_variant("BRAF V600E", session=session)
