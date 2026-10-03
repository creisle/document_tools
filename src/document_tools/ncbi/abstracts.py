import logging
import sqlite3
from typing import TypedDict, cast
from xml.etree import ElementTree as ET

import pandas as pd

from ..util import append_df_to_sql
from .db import connect
from .metadata import MAX_IDS, ArticleMetadataInput, get_metadata
from .ncbi_util import (
    DEFAULT_SESSION,
    EFETCH_URL,
    convert_xml_to_bioc,
    get_plaintext_abstract_from_bioc,
    split_xml_article_sets,
)

TABLE_NAME = "pubmed_abstracts"


class PubMedAbstractInput(TypedDict):
    pmid: str
    xml: str
    bioc: str
    text: str


class PubMedAbstract(PubMedAbstractInput):
    id: int
    last_updated_at: str


class PubMedAbstractWithMetadata(ArticleMetadataInput, PubMedAbstract):
    pass


def create_db_table(conn: sqlite3.Connection):
    conn.execute(f"""\
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pmid VARCHAR NOT NULL,
    xml VARCHAR NOT NULL,
    bioc VARCHAR,
    text VARCHAR,
    last_updated_at VARCHAR NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
    for field in ["pmid"]:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TABLE_NAME}_{field} ON {TABLE_NAME}({field})"
        )


def get_abstracts_from_db(
    conn: sqlite3.Connection, pmids: list[str] | None = None, chunk_size: int = 200
) -> list[PubMedAbstract]:
    if pmids is None:
        return [
            cast(PubMedAbstract, dict(r))
            for r in conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()
        ]

    result: list[PubMedAbstract] = []
    for chunk_i in range(0, len(pmids), chunk_size):
        chunk = pmids[chunk_i : chunk_i + chunk_size]
        param_list = ", ".join([f":param{i}" for i in range(len(chunk))])
        result.extend(
            [
                cast(PubMedAbstract, dict(r))
                for r in conn.execute(
                    f"SELECT * FROM {TABLE_NAME} WHERE pmid IN ({param_list})", chunk
                ).fetchall()
            ]
        )

    return result


def add_abstracts_to_db(
    conn: sqlite3.Connection, documents: list[PubMedAbstractInput] | pd.DataFrame
):
    if not isinstance(documents, pd.DataFrame):
        df = pd.DataFrame.from_records(documents)
    else:
        df = documents[["pmid", "xml", "bioc", "text"]].copy()

    append_df_to_sql(df, TABLE_NAME, conn)


def fetch_abstracts_from_api(
    pmids: list[str], chunk_size: int = MAX_IDS, session=DEFAULT_SESSION
) -> dict[str, str]:
    assert not any(i.startswith("PMC") for i in pmids), (
        f"a PMCID was input, only PMIDs are acceptable. please convert IDs before passing them here: {[i.startswith('PMC') for i in pmids]}"
    )
    # https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id=39508255,37906191
    result = {}
    for chunk_i in range(0, len(pmids), chunk_size):
        chunk = pmids[chunk_i : chunk_i + chunk_size]
        resp = session.get(EFETCH_URL, params={"db": "pubmed", "id": ",".join(chunk)})
        if not resp.from_cache:
            logging.info(f"GET {resp.url}")
        resp.raise_for_status()
        try:
            pmid2xml = split_xml_article_sets(resp)
        except ET.ParseError:
            logging.info(f"RETRY GET {resp.url}")
            resp = session.get(
                EFETCH_URL,
                params={"db": "pubmed", "id": ",".join(chunk)},
                force_refresh=True,  # type: ignore
            )
            resp.raise_for_status()
            pmid2xml = split_xml_article_sets(resp)
        result.update(pmid2xml)
    return result


def load_abstracts_from_api(conn: sqlite3.Connection, ids: list[str]):
    """
    Look up PMIDs from external API and then load them to the DB
    """
    current_abstract_ids = {r["pmid"] for r in get_abstracts_from_db(conn, ids)}
    missing_ids = list(set(ids) - current_abstract_ids)
    abstracts = fetch_abstracts_from_api(missing_ids)

    records = []
    for pmid, abstract in abstracts.items():
        bioc_doc = convert_xml_to_bioc(abstract, "pubmed")
        text_doc = get_plaintext_abstract_from_bioc(bioc_doc)
        records.append(
            {"pmid": pmid, "text": text_doc, "bioc": bioc_doc, "xml": abstract}
        )

    add_abstracts_to_db(conn, records)
    still_missing = set(missing_ids) - set(abstracts)
    if still_missing:
        logging.warning(f"some IDs could not be found via PubMed: {still_missing}")


def get_abstracts(
    ids: list[str], conn: sqlite3.Connection | None = None, strict=False
) -> pd.DataFrame:
    """
    Returns a dataframe with the following columns
        - bioc: the bioc conversion of the XML document
        - doi
        - id: DB document ID for the abstract
        - journal
        - last_updated: the date this was last uploaded into the abstracts table
        - pmcid
        - pmid
        - pubdate
        - text: the plaintext version of the XML
        - title
        - xml: the raw XML
    """
    if conn is None:
        db_conn = connect()
    else:
        db_conn = conn

    try:
        meta_df = pd.DataFrame.from_records(
            get_metadata(ids, db_conn, strict=strict)
        ).drop(columns=["id", "last_updated_at"])
        load_abstracts_from_api(db_conn, meta_df.pmid.tolist())

        abstracts = get_abstracts_from_db(db_conn, meta_df.pmid.tolist())

        if len(abstracts):
            abstract_df = pd.DataFrame.from_records(abstracts)
        else:
            abstract_df = pd.DataFrame(columns=["pmid"])

        abstract_df = abstract_df.merge(meta_df, how="left", on=["pmid"])

        # retain the order of the original ID list
        abstract_df["_sort_order"] = abstract_df.pmid.apply(
            lambda pmid: ids.index(pmid)
        )
        abstract_df = (
            abstract_df.sort_values(["_sort_order"])
            .reset_index(drop=True)
            .drop(columns=["_sort_order"])
        )
        return abstract_df
    finally:
        if conn is None:
            db_conn.close()
