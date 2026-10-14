"""Shared DOI normalization without client or database dependencies."""

import re
from urllib.parse import unquote, urlsplit


def normalize_doi(doi: str) -> str:
    """Return a lowercase bare DOI; raise ValueError for invalid input.

    Accept bare DOIs, ``doi:`` prefixes, and http(s) doi.org / dx.doi.org
    resolver URLs. Decode URL paths once, preserving punctuation in bare DOIs.
    This checks syntax only, not whether the DOI has been registered.
    """
    if not isinstance(doi, str):
        raise ValueError("DOI must be a string")  # noqa: TRY004
    value = doi.strip()
    value = re.sub(r"^doi:\s*", "", value, flags=re.IGNORECASE)
    if re.match(r"^https?://", value, flags=re.IGNORECASE):
        parsed = urlsplit(value)
        if parsed.netloc.lower() not in {"doi.org", "dx.doi.org"}:
            raise ValueError(f"Unsupported DOI URL: {doi!r}")
        value = unquote(parsed.path.removeprefix("/"))
    if not re.fullmatch(r"10\.\d{4,9}/[^\s]+", value) or any(
        ord(char) < 32 or ord(char) == 127 for char in value
    ):
        raise ValueError(f"Invalid DOI: {doi!r}")
    return value.lower()
