import pytest
import requests

from document_tools.clients.pubmed_search import ESEARCH_URL, esearch_req

SEARCH_PARAMS = {"db": "pubmed", "term": "TP53", "retmode": "json", "sort": "relevance"}


class FakeResponse:
    def __init__(self, data=None, *, text="", json_error=None, from_cache=False, url=ESEARCH_URL):
        self._data = data
        self.text = text
        self._json_error = json_error
        self.from_cache = from_cache
        self.url = url

    def raise_for_status(self):
        return None

    def json(self):
        if self._json_error:
            raise self._json_error
        return self._data


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


@pytest.mark.parametrize(
    "bad_result",
    [{"ERROR": "Search is temporarily unavailable"}, {"count": "10"}, {"idlist": ["1", "2"]}],
)
def test_esearch_req_refreshes_invalid_esearch_result(bad_result):
    session = FakeSession(
        [
            FakeResponse({"esearchresult": bad_result}, from_cache=True),
            FakeResponse({"esearchresult": {"idlist": ["123", "456"], "count": "2"}}),
        ]
    )

    ids, count = esearch_req(SEARCH_PARAMS, retstart=0, retmax=10, session=session)

    assert ids == ["123", "456"]
    assert count == "2"
    assert len(session.calls) == 2
    assert session.calls[1] == (
        ESEARCH_URL,
        {"params": {"retstart": 0, "retmax": 10, **SEARCH_PARAMS}, "force_refresh": True},
    )


def test_esearch_req_refreshes_non_dict_esearch_result():
    session = FakeSession(
        [
            FakeResponse({"esearchresult": "server error"}, from_cache=True),
            FakeResponse({"esearchresult": {"idlist": ["123"], "count": "1"}}),
        ]
    )

    ids, count = esearch_req(SEARCH_PARAMS, retstart=0, retmax=10, session=session)

    assert ids == ["123"]
    assert count == "1"
    assert len(session.calls) == 2


def test_esearch_req_refreshes_invalid_json():
    session = FakeSession(
        [
            FakeResponse(
                text="Internal server error",
                json_error=requests.exceptions.JSONDecodeError("Expecting value", "", 0),
                from_cache=True,
            ),
            FakeResponse({"esearchresult": {"idlist": ["123"], "count": "1"}}),
        ]
    )

    ids, count = esearch_req(SEARCH_PARAMS, retstart=0, retmax=10, session=session)

    assert ids == ["123"]
    assert count == "1"
    assert len(session.calls) == 2


def test_esearch_req_does_not_refresh_valid_response():
    session = FakeSession(
        [FakeResponse({"esearchresult": {"idlist": ["123", "456"], "count": "2"}})]
    )

    ids, count = esearch_req(SEARCH_PARAMS, retstart=0, retmax=10, session=session)

    assert ids == ["123", "456"]
    assert count == "2"
    assert len(session.calls) == 1
