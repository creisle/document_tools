from __future__ import annotations

from pathlib import Path

import requests


class RecordedSession(requests.Session):
    """Requests-like session that serves previously captured HTTP responses from disk."""

    def __init__(self, fixture: str | Path, *, status_code: int = 200):
        # Initialize the base requests.Session attributes
        super().__init__()
        self.fixture = Path(fixture)
        self.status_code = status_code
        self.calls: list[dict] = []

    def get(self, url, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append({"url": url, "params": params, "kwargs": dict(kwargs)})

        prepared = requests.Request("GET", url, params=params).prepare()
        response = requests.Response()
        response.status_code = self.status_code
        response.url = prepared.url
        response.request = prepared
        response._content = self.fixture.read_bytes()
        response.encoding = "utf-8"
        response.from_cache = True
        return response
