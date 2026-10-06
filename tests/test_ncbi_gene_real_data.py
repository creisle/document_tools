from __future__ import annotations

from pathlib import Path

from document_tools.clients.ncbi import ESUMMARY_URL
from document_tools.clients.ncbi_gene import fetch_genes_from_api

from .helpers import RecordedSession

DATA = Path(__file__).parent / "data" / "api"


def test_fetch_genes_from_recorded_ncbi_response():
    session = RecordedSession(DATA / "gene_esummary_7157_672.json")

    result = fetch_genes_from_api(["7157", "672"], session=session)

    assert set(result) == {"7157", "672"}
    assert result["7157"]["name"] == "TP53"
    assert result["7157"]["description"] == "tumor protein p53"
    assert result["7157"]["organism"]["taxid"] == 9606
    assert result["672"]["name"] == "BRCA1"
    assert session.calls == [
        {
            "url": ESUMMARY_URL,
            "params": {"db": "gene", "id": "7157,672", "retmode": "json"},
            "kwargs": {"headers": {"Accept": "application/json"}},
        }
    ]
