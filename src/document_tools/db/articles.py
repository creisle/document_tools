"""PostgreSQL persistence for PubMed article metadata, abstracts, and PMC documents."""

from ..types import DbConnection
from .postgres import connect as _connect


def connect(read_only: bool = False, **kwargs) -> DbConnection:
    """Connect to PostgreSQL and ensure article tables exist for writable sessions."""
    conn = _connect(read_only=read_only, **kwargs)
    if not read_only:
        from ..clients import pmc, pubmed_abstracts, pubmed_metadata

        pubmed_abstracts.create_db_table(conn)
        pubmed_metadata.create_db_table(conn)
        pmc.create_db_table(conn)
    return conn


def init_tables() -> None:
    conn = connect()
    conn.close()


# Re-export the persistence surface from the modules that own the schemas.
from ..clients.pubmed_abstracts import (  # noqa: E402
    PubMedAbstract,
    PubMedAbstractInput,
    add_abstracts_to_db,
    get_abstracts_from_db,
)
from ..clients.pubmed_abstracts import create_db_table as create_abstracts_table
from ..clients.pubmed_metadata import (  # noqa: E402
    ArticleMetadata,
    ArticleMetadataInput,
    add_metadata_to_db,
    get_metadata_from_db,
)
from ..clients.pubmed_metadata import create_db_table as create_metadata_table

__all__ = [
    "ArticleMetadata",
    "ArticleMetadataInput",
    "PubMedAbstract",
    "PubMedAbstractInput",
    "add_abstracts_to_db",
    "add_metadata_to_db",
    "connect",
    "create_abstracts_table",
    "create_metadata_table",
    "get_abstracts_from_db",
    "get_metadata_from_db",
    "init_tables",
]
