from .metadata import MAX_IDS
from .ncbi_util import (
    DEFAULT_SESSION,
    ESUMMARY_URL,
)


def fetch_genes_from_api(
    gene_ids: list[str], chunk_size: int = MAX_IDS, session=DEFAULT_SESSION
) -> dict[str, str]:
    # https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id=39508255,37906191
    result = {}
    for chunk_i in range(0, len(gene_ids), chunk_size):
        chunk = gene_ids[chunk_i : chunk_i + chunk_size]
        resp = session.get(
            ESUMMARY_URL,
            params={"db": "gene", "id": ",".join(chunk), "retmode": "json"},
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
        for uid in data["result"]["uids"]:
            result[uid] = data["result"][uid]
    return result
