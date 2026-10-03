import glob
import os
import sqlite3
from functools import lru_cache
from typing import TypedDict, cast

import pandas as pd

from ..util import append_df_to_sql
from .aws import get_xml_files
from .db import connect
from .metadata import get_metadata
from .ncbi_util import BASE_DATA_FOLDER, check_abstract_only, convert_xml_to_bioc

TABLE_NAME = "pmc_files"


class PMCDocumentInput(TypedDict):
    pmcid: str
    version: str | None
    is_historical_ocr: bool
    is_manuscript: bool
    is_pmc_openaccess: bool
    license_code: str
    xml: str
    bioc: str


class PMCDocument(PMCDocumentInput):
    id: int
    last_updated_at: str


def create_db_table(conn: sqlite3.Connection):
    conn.execute(f"""\
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pmcid VARCHAR NOT NULL,
    version INTEGER,
    is_historical_ocr INTEGER NOT NULL CHECK (is_historical_ocr IN (0, 1)),
    is_manuscript INTEGER NOT NULL CHECK (is_manuscript IN (0, 1)),
    is_pmc_openaccess INTEGER NOT NULL CHECK (is_pmc_openaccess IN (0, 1)),
    license_code VARCHAR,
    xml VARCHAR NOT NULL,
    bioc VARCHAR,
    last_updated_at VARCHAR NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
    for field in ["pmcid"]:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TABLE_NAME}_{field} ON {TABLE_NAME}({field})"
        )


def get_documents_from_db(
    conn: sqlite3.Connection, pmcids: list[str] | None = None, chunk_size: int = 200
) -> list[PMCDocument]:
    if pmcids is None:
        return [
            cast(PMCDocument, dict(r))
            for r in conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()
        ]

    result: list[PMCDocument] = []
    for chunk_i in range(0, len(pmcids), chunk_size):
        chunk = pmcids[chunk_i : chunk_i + chunk_size]
        param_list = ", ".join([f":param{i}" for i in range(len(chunk))])
        result.extend(
            [
                cast(PMCDocument, dict(r))
                for r in conn.execute(
                    f"SELECT * FROM {TABLE_NAME} WHERE pmcid IN ({param_list})", chunk
                ).fetchall()
            ]
        )

    return result


def add_documents_to_db(
    conn: sqlite3.Connection, documents: list[PMCDocumentInput] | pd.DataFrame
):
    if not isinstance(documents, pd.DataFrame):
        df = pd.DataFrame.from_records(documents)[
            [
                "pmcid",
                "version",
                "is_historical_ocr",
                "is_manuscript",
                "is_pmc_openaccess",
                "license_code",
                "xml",
                "bioc",
            ]
        ]
    else:
        df = documents[
            [
                "pmcid",
                "version",
                "is_historical_ocr",
                "is_manuscript",
                "is_pmc_openaccess",
                "license_code",
                "xml",
                "bioc",
            ]
        ].copy()
    return append_df_to_sql(df, TABLE_NAME, conn)


def get_local_oa_xml(
    pmc_id: str, base_data_folder: str = BASE_DATA_FOLDER
) -> str | None:
    """
    Get the XML file from the data folder if it exists, otherwise request from NCBI

    The archive file folders follow the pattern 000xxxxxx, so PMC IDs should be padded to 9 digits with leading zeros

    Args:
        base_data_folder: default configured cache data directory

    Returns:
        str: the xml content
        bool: if the file was found in the OA files


    """
    padded_pmc_id = "PMC" + pmc_id.replace("PMC", "").lstrip("0").rjust(9, "0")
    oa_local_files = list(
        glob.glob(
            os.path.join(
                base_data_folder,
                "pmc",
                "oa_bulk",
                "oa_*",
                padded_pmc_id,
                f"{pmc_id.upper()}.xml",
            )
        )
    )
    if oa_local_files:
        assert len(oa_local_files) == 1
        with open(oa_local_files[0], "r") as fh:
            content = fh.read()
        return content
    return None


def get_local_author_xml(
    pmc_id: str, base_data_folder: str = BASE_DATA_FOLDER
) -> str | None:
    """
    Get the XML file from the data folder if it exists, otherwise request from NCBI

    The archive file folders follow the pattern 000xxxxxx, so PMC IDs should be padded to 9 digits with leading zeros

    Args:
        base_data_folder: default configured cache data directory

    Returns:
        str: the xml content
        bool: if the file was found in the OA files


    """
    padded_pmc_id = "PMC" + pmc_id.replace("PMC", "").lstrip("0").rjust(9, "0")
    oa_local_files = list(
        glob.glob(
            os.path.join(
                base_data_folder,
                "pmc",
                "author_manuscripts",
                padded_pmc_id,
                f"{pmc_id.upper()}.xml",
            )
        )
    )
    if oa_local_files:
        assert len(oa_local_files) == 1
        with open(oa_local_files[0], "r") as fh:
            content = fh.read()
        return content
    return None


@lru_cache(maxsize=4096)
def get_local_license_data(base_data_folder=BASE_DATA_FOLDER):
    return pd.read_csv(
        os.path.join(base_data_folder, "pmc", "oa_file_list.csv")
    ).rename(columns={"Accession ID": "pmcid", "License": "license_code"})


def load_documents_from_api(
    conn: sqlite3.Connection, pmcids: list[str], base_data_folder=BASE_DATA_FOLDER
):
    """
    Look up PMCIDs from external API and then load them to the DB
    """
    pmcids = [p.upper().strip() for p in pmcids]
    assert all(p.startswith("PMC") for p in pmcids), (
        f"some IDs do not start with PMC which is expected for a PMCID: {[p for p in pmcids if not p.startswith('PMC')]}"
    )
    current_ids = {r["pmcid"] for r in get_documents_from_db(conn, pmcids)}
    missing_ids = list(set(pmcids) - current_ids)

    if missing_ids:
        # first try local file system first
        new_xml_files: list[dict] = []
        for pmcid in missing_ids:
            oa_local = get_local_oa_xml(pmcid, base_data_folder=base_data_folder)
            if oa_local and not check_abstract_only(oa_local):
                new_xml_files.append(
                    {
                        "bioc": convert_xml_to_bioc(oa_local, "pmc"),
                        "xml": oa_local,
                        "is_historical_ocr": False,
                        "is_manuscript": False,
                        "is_pmc_openaccess": True,
                        "pmcid": pmcid,
                    }
                )
            author_local = get_local_author_xml(
                pmcid, base_data_folder=base_data_folder
            )
            if author_local and not check_abstract_only(author_local):
                new_xml_files.append(
                    {
                        "bioc": convert_xml_to_bioc(author_local, "pmc"),
                        "xml": author_local,
                        "is_historical_ocr": False,
                        "is_manuscript": True,
                        "is_pmc_openaccess": bool(oa_local),
                        "pmcid": pmcid,
                    }
                )

        license_df = get_local_license_data(base_data_folder)
        local_xml_df = pd.DataFrame.from_records(new_xml_files).merge(
            license_df[["pmcid", "license_code"]]
        )
        local_xml_df["version"] = None  # not known since
        add_documents_to_db(conn, local_xml_df)

        missing_ids = list(set(missing_ids) - set(local_xml_df.pmcid.unique()))

    if missing_ids:
        # try aws if the local file system did not have them
        doc_df = get_xml_files(missing_ids)
        doc_df["bioc"] = doc_df.xml.apply(lambda xml: convert_xml_to_bioc(xml, "pmc"))
        add_documents_to_db(conn, doc_df)

    return get_documents_from_db(conn, pmcids)


def get_documents(
    ids: list[str], conn: sqlite3.Connection | None = None
) -> list[PMCDocument]:
    if conn is None:
        db_conn = connect()
    else:
        db_conn = conn

    try:
        meta_df = pd.DataFrame.from_records(get_metadata(ids, db_conn))
        meta_df = meta_df[~meta_df.pmcid.isna()]
        pmcids = list(meta_df.pmcid.unique())
        load_documents_from_api(db_conn, pmcids)
        return get_documents_from_db(db_conn, pmcids)
    finally:
        if conn is None:
            db_conn.close()
