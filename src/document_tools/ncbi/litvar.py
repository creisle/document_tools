from urllib.parse import quote

from .ncbi_util import DEFAULT_SESSION, LITVAR_URL

BASE_URL = f"{LITVAR_URL}/variant"


def get_publications_related_to_variant(
    variant, session=DEFAULT_SESSION
) -> list[str] | None:

    resp = session.get(f"{BASE_URL}/autocomplete", params={"query": variant})
    resp.raise_for_status()

    result = resp.json()
    if len(result) == 0:
        return None
    variant_id = result[0]["_id"]
    variant_id = quote(variant_id, safe="/")

    resp = session.get(f"{BASE_URL}/get/{variant_id}/publications")
    resp.raise_for_status()

    publications = resp.json()
    return publications["pmids"]
