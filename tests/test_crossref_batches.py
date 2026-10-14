# ruff: noqa: S106 -- deliberately fake credentials
import logging
from io import BytesIO
from unittest.mock import Mock

import pytest
import requests
import requests_cache
from requests.adapters import BaseAdapter
from urllib3.response import HTTPResponse

from document_tools.clients import crossref


def work(doi):
    return {"DOI": doi, "abstract": "<jats:p>Deposited abstract.</jats:p>"}


def reply(items, *, total=None):
    response = Mock(status_code=200, from_cache=False, url=crossref.WORKS_URL)
    response.json.return_value = {
        "status": "ok",
        "message-type": "work-list",
        "message": {"items": items, "total-results": len(items) if total is None else total},
    }
    return response


def test_batch_deduplicates_preserves_order_and_omits_missing():
    a, b = work("10.1000/A"), work("10.1000/B")
    session = Mock()
    session.get.return_value = reply([b, a])
    result = crossref.fetch_works_from_api(
        ["10.1000/A", "https://doi.org/10.1000/a", "10.1000/missing", "10.1000/b"],
        session=session,
        mailto="test@example.org",
        api_token="token",
        force_refresh=True,
    )
    assert list(result) == ["10.1000/a", "10.1000/b"]
    assert result == {"10.1000/a": a, "10.1000/b": b}
    session.get.assert_called_once()
    args, kwargs = session.get.call_args
    assert args == (crossref.WORKS_URL,)
    assert kwargs["params"] == {
        "mailto": "test@example.org",
        "filter": "doi:10.1000/a,doi:10.1000/missing,doi:10.1000/b",
        "rows": 3,
    }
    assert "select" not in kwargs["params"]  # Retain full bibliographic metadata.
    assert kwargs["headers"]["Crossref-Plus-API-Token"] == "Bearer token"
    assert kwargs["force_refresh"] is True
    assert kwargs["expire_after"] == 604800
    assert kwargs["timeout"] == 30
    assert kwargs["allow_redirects"] is False


def test_chunking_and_singleton_tail(monkeypatch):
    dois = [f"10.1000/{i}" for i in range(5)]
    session = Mock()
    session.get.side_effect = [
        reply([work(d) for d in dois[:2]]),
        reply([work(d) for d in dois[2:4]]),
    ]
    fetch = Mock(return_value=work(dois[4]))
    monkeypatch.setattr(crossref, "get_work", fetch)
    result = crossref.fetch_works_from_api(dois, session=session, batch_size=2)
    assert list(result) == dois
    assert session.get.call_count == 2
    fetch.assert_called_once_with(
        dois[4], session=session, mailto=None, api_token=None, force_refresh=False
    )


def test_default_batches_of_fifty():
    dois = [f"10.1000/{i}" for i in range(102)]
    session = Mock()
    session.get.side_effect = [
        reply([work(d) for d in dois[i : i + 50]]) for i in range(0, 102, 50)
    ]
    assert list(crossref.fetch_works_from_api(dois, session=session)) == dois
    assert [c.kwargs["params"]["rows"] for c in session.get.call_args_list] == [50, 50, 2]


def test_empty_input_no_request(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(crossref, "_default_session", factory)
    assert crossref.fetch_works_from_api([]) == {}
    factory.assert_not_called()


@pytest.mark.parametrize("size", [0, -1, 1001, True, 1.5, "50", None])
def test_invalid_batch_size(size):
    session = Mock()
    with pytest.raises(ValueError, match="batch_size"):
        crossref.fetch_works_from_api(["10.1000/a"], session=session, batch_size=size)
    session.get.assert_not_called()


def test_singleton_missing_and_size_one(monkeypatch):
    fetch = Mock(side_effect=[work("10.1000/a"), None])
    monkeypatch.setattr(crossref, "get_work", fetch)
    assert crossref.fetch_works_from_api(["10.1000/A", "10.1000/missing"], batch_size=1) == {
        "10.1000/a": work("10.1000/a")
    }
    assert fetch.call_count == 2


def test_comma_doi_falls_back_without_affecting_order(monkeypatch):
    special = "10.1000/a,b"
    session = Mock()
    session.get.return_value = reply([work("10.1000/c"), work("10.1000/d")])
    fetch = Mock(return_value=work(special))
    monkeypatch.setattr(crossref, "get_work", fetch)
    assert list(
        crossref.fetch_works_from_api([special, "10.1000/c", "10.1000/d"], session=session)
    ) == [special, "10.1000/c", "10.1000/d"]
    assert session.get.call_args.kwargs["params"]["filter"] == "doi:10.1000/c,doi:10.1000/d"
    assert fetch.call_args.args == (special,)


def test_uses_list_rate_limit(monkeypatch):
    session = Mock()
    session.get.return_value = reply([])
    factory = Mock(return_value=session)
    monkeypatch.setattr(crossref, "_default_session", factory)
    assert crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"]) == {}
    factory.assert_called_once_with(per_second=1)


@pytest.mark.parametrize(
    "items,total",
    [
        ([work("10.1000/unrequested")], 1),
        ([work("10.1000/a"), work("10.1000/A")], 2),
        ([{}], 1),
        ([None], 1),
        ([work("10.1000/a")], 2),
        ([], -1),
        ([], True),
        ([], "0"),
    ],
)
def test_invalid_or_incomplete_batch(items, total):
    session = Mock()
    session.get.return_value = reply(items, total=total)
    with pytest.raises(ValueError):
        crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"], session=session)


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "error", "message-type": "work-list"},
        {"status": "ok", "message-type": "work"},
        {"status": "ok", "message-type": "work-list", "message": None},
        {"status": "ok", "message-type": "work-list", "message": {"items": {}}},
    ],
)
def test_invalid_envelope(payload):
    session = Mock()
    session.get.return_value = reply([])
    session.get.return_value.json.return_value = payload
    with pytest.raises(ValueError):
        crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"], session=session)


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
def test_http_errors_propagate_without_individual_retry(status):
    session = Mock()
    response = reply([])
    response.status_code = status
    response.raise_for_status.side_effect = requests.HTTPError(str(status))
    session.get.return_value = response
    with pytest.raises(requests.HTTPError):
        crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"], session=session)
    session.get.assert_called_once()
    response.json.assert_not_called()


def test_redirect_not_followed():
    session = Mock()
    session.get.return_value = reply([])
    session.get.return_value.status_code = 301
    with pytest.raises(ValueError, match="redirect"):
        crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"], session=session)


@pytest.mark.parametrize("cached", [False, True])
def test_logging_only_on_network(caplog, cached):
    session = Mock()
    session.get.return_value = reply([])
    session.get.return_value.from_cache = cached
    with caplog.at_level(logging.INFO):
        crossref.fetch_works_from_api(["10.1000/a", "10.1000/b"], session=session)
    assert (f"GET {crossref.WORKS_URL}" in caplog.text) is (not cached)


class BatchAdapter(BaseAdapter):
    def __init__(self):
        self.calls = 0

    def send(self, request, **kwargs):
        import json

        self.calls += 1
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = json.dumps(
            {
                "status": "ok",
                "message-type": "work-list",
                "message": {"items": [work("10.1000/a"), work("10.1000/b")], "total-results": 2},
            }
        ).encode()
        response.raw = HTTPResponse(
            body=BytesIO(response._content),
            status=200,
            preload_content=False,
            request_url=request.url,
        )
        return response

    def close(self):
        pass


def test_actual_http_cache_and_force_refresh():
    with requests_cache.CachedSession(
        backend="memory", ignored_parameters=["mailto", "Crossref-Plus-API-Token"]
    ) as session:
        adapter = BatchAdapter()
        session.mount("https://", adapter)
        dois = ["10.1000/a", "10.1000/b"]
        first = crossref.fetch_works_from_api(
            dois, session=session, mailto="first@example.org", api_token="first"
        )
        assert (
            crossref.fetch_works_from_api(
                dois, session=session, mailto="second@example.org", api_token="second"
            )
            == first
        )
        assert adapter.calls == 1
        assert crossref.fetch_works_from_api(dois, session=session, force_refresh=True) == first
        assert adapter.calls == 2
