"""PostgreSQL persistence for PubMed/Crossref abstracts, article metadata, and PMC documents."""

from ..clients import crossref_abstracts, pmc, pubmed_abstracts, pubmed_metadata
from ..clients.crossref_abstracts import add_abstracts_to_db as add_crossref_abstracts_to_db
from ..clients.crossref_abstracts import create_db_table as create_crossref_abstracts_table
from ..clients.crossref_abstracts import get_abstracts_from_db as get_crossref_abstracts_from_db

# Re-export the persistence surface from the modules that own the schemas.
from ..clients.pubmed_abstracts import (
    PubMedAbstract,
    PubMedAbstractInput,
    add_abstracts_to_db,
    get_abstracts_from_db,
)
from ..clients.pubmed_abstracts import create_db_table as create_abstracts_table
from ..clients.pubmed_metadata import (
    ArticleMetadata,
    ArticleMetadataInput,
    add_metadata_to_db,
    get_metadata_from_db,
)
from ..clients.pubmed_metadata import create_db_table as create_metadata_table
from ..types import CrossrefAbstract, CrossrefAbstractInput, DbConnection
from .postgres import connect as _connect


def connect(read_only: bool = False, **kwargs) -> DbConnection:
    """Connect to PostgreSQL and ensure article tables exist for writable sessions."""
    conn = _connect(read_only=read_only, **kwargs)
    if not read_only:
        pubmed_abstracts.create_db_table(conn)
        pubmed_metadata.create_db_table(conn)
        pmc.create_db_table(conn)
        crossref_abstracts.create_db_table(conn)
    return conn


def init_tables() -> None:
    conn = connect()
    conn.close()


__all__ = [
    "ArticleMetadata",
    "ArticleMetadataInput",
    "CrossrefAbstract",
    "CrossrefAbstractInput",
    "PubMedAbstract",
    "PubMedAbstractInput",
    "add_abstracts_to_db",
    "add_crossref_abstracts_to_db",
    "add_metadata_to_db",
    "connect",
    "create_abstracts_table",
    "create_crossref_abstracts_table",
    "create_metadata_table",
    "get_abstracts_from_db",
    "get_crossref_abstracts_from_db",
    "get_metadata_from_db",
    "init_tables",
]
