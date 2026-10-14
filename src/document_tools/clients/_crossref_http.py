"""Shared Crossref authentication and cached adapter settings."""

from functools import lru_cache
from typing import TYPE_CHECKING

from ..cache import setup_cached_session
from ..config import CROSSREF_CONFIG, HTTP_CACHE_FILE

if TYPE_CHECKING:
    import requests_cache

WORKS_URL = "https://api.crossref.org/works"
API_EXPIRY = 7 * 24 * 60 * 60


@lru_cache(maxsize=2)
def _default_session(*, per_second: int = 5) -> "requests_cache.CachedSession":
    # A separate session avoids forwarding NCBI authentication headers to Crossref.
    return setup_cached_session(
        cache_name=str(HTTP_CACHE_FILE),
        expire_after=API_EXPIRY,
        allowable_codes=(200, 404),
        cache_control=False,
        per_second=per_second,
        ignored_parameters=["Crossref-Plus-API-Token", "mailto"],
    )


def _request_options(
    *, mailto: str | None = None, api_token: str | None = None
) -> tuple[dict[str, str], dict[str, str]]:
    """Build shared Crossref identification headers and query parameters."""
    token = CROSSREF_CONFIG.api_token if api_token is None else api_token
    email = CROSSREF_CONFIG.mailto if mailto is None else mailto
    token = token.strip() if token else None
    if token and ("\r" in token or "\n" in token):
        raise ValueError("Crossref API token cannot contain newlines")
    headers = {"User-Agent": "document-tools/0.1.0 (Crossref metadata client)"}
    if token:
        headers["Crossref-Plus-API-Token"] = f"Bearer {token}"
    return headers, {"mailto": email} if email else {}
