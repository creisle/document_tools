"""High-level article retrieval API."""

from .clients.pmc import get_documents
from .clients.pubmed_abstracts import get_abstracts
from .clients.pubmed_metadata import get_metadata

__all__ = ["get_abstracts", "get_documents", "get_metadata"]
