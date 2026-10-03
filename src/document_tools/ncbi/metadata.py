import logging
import re
import sqlite3
from typing import TypedDict, cast

import pandas as pd
import requests
import tqdm

from ..util import append_df_to_sql
from .db import connect
from .ncbi_util import DEFAULT_SESSION

ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
MAX_IDS: int = 50
MAX_SEARCH_TERMS = 20
TABLE_NAME = "article_metadata"
TABLE_INPUT_COLS = ["pmid", "doi", "journal", "pmcid", "pubdate", "pubtype", "title"]


class ArticleMetadataInput(TypedDict):
    pmid: str
    doi: str | None
    journal: str | None
    pmcid: str | None
    pubdate: str | None
    pubtype: str | None
    title: str | None


class ArticleMetadata(ArticleMetadataInput):
    id: int
    last_updated_at: str


def create_db_table(conn: sqlite3.Connection):
    conn.execute(f"""\
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doi VARCHAR,
    journal VARCHAR,
    pmcid VARCHAR,
    pmid VARCHAR NOT NULL,
    pubdate VARCHAR,
    pubtype VARCHAR,
    title VARCHAR,
    last_updated_at VARCHAR NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
    for field in ["pmid", "pmcid"]:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TABLE_NAME}_{field} ON {TABLE_NAME}({field})"
        )


def get_metadata_from_db(
    conn: sqlite3.Connection, ids: list[str] | None = None, chunk_size: int = 200
) -> list[ArticleMetadata]:
    """
    Args:
        ids: a list of pmc/pubmed IDs
    """
    if ids is None:
        return [
            cast(ArticleMetadata, dict(r))
            for r in conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()
        ]

    result: list[ArticleMetadata] = []
    for chunk_i in range(0, len(ids), chunk_size):
        chunk = ids[chunk_i : chunk_i + chunk_size]
        param_list = ", ".join([f":param{i}" for i in range(len(chunk))])
        result.extend(
            [
                cast(ArticleMetadata, dict(r))
                for r in conn.execute(
                    f"SELECT * FROM {TABLE_NAME} WHERE pmcid IN ({param_list}) OR pmid IN ({param_list})",
                    chunk,
                ).fetchall()
            ]
        )

    return result


def add_metadata_to_db(
    conn: sqlite3.Connection, documents: list[ArticleMetadataInput] | pd.DataFrame
) -> int:
    if not isinstance(documents, pd.DataFrame):
        df = pd.DataFrame.from_records(documents)
    else:
        df = documents[TABLE_INPUT_COLS].copy()
    return append_df_to_sql(df, TABLE_NAME, conn)


def _get_pubmed_metadata(
    id_list: list[str],
    raise_on_error: bool = True,
    max_chunk_size=MAX_IDS,
    database="pubmed",
    retry=3,
    force_refresh=False,
    quiet=False,
    session=DEFAULT_SESSION,
) -> list[dict]:
    id_list = list({str(i) for i in id_list} - {""})  # remove duplicates
    result = []

    for chunk_start in tqdm.tqdm(
        range(0, len(id_list), max_chunk_size),
        desc="fetching article metadata",
        disable=len(id_list) < 50 or quiet,
    ):
        chunk = id_list[chunk_start : chunk_start + max_chunk_size]
        chunk_repr = (
            f"Array[{len(chunk)}]"
            if len(chunk) > 5
            else ",".join([str(c) for c in chunk])
        )

        try:
            resp = session.get(
                ESUMMARY_URL,
                params={
                    "db": database,
                    "id": ",".join([str(c) for c in chunk]),
                    "retmode": "json",
                },
                force_refresh=force_refresh,  # type: ignore
            )
            if not resp.from_cache:
                logging.info(f"GET {ESUMMARY_URL}?db={database}&id={chunk_repr}")
            resp.raise_for_status()
        except (
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.HTTPError,
        ) as err:
            assert err.response is not None
            if (
                isinstance(err, requests.exceptions.ChunkedEncodingError)
                or err.response.status_code == 500
            ):
                if max_chunk_size <= 1:
                    if retry == 0:
                        raise
                    retry -= 1
                    logging.warning(f"retrying request. failed on error: {err}")
                    result.extend(
                        _get_pubmed_metadata(
                            chunk,
                            raise_on_error,
                            database=database,
                            max_chunk_size=1,
                            retry=retry - 1,
                            quiet=True,
                        )
                    )
                    continue
                logging.warning(
                    f"failed to fetch {database} metadata for IDs. Will try in smaller chunks to narrow down problem: {chunk}"
                )
                result.extend(
                    _get_pubmed_metadata(
                        chunk,
                        raise_on_error,
                        database=database,
                        max_chunk_size=max_chunk_size // 3,
                        quiet=True,
                    )
                )
                continue
            raise
        resp_json = resp.json()

        if "result" not in resp_json:
            if "error" in resp_json:
                resp.raise_for_status()
            raise AssertionError(f'response body has no field "result": {resp_json}')
        content = [v for k, v in resp_json["result"].items() if k != "uids"]
        if len(content) != len(chunk):
            missing_ids = set(chunk) - set(resp_json["result"]["uids"])
            msg = f"number of records retrieved ({len(content)}) from {database} does not match the number of records requested ({len(chunk)}). Failed to fetch: {list(missing_ids)}"
            if not force_refresh:
                result.extend(
                    _get_pubmed_metadata(
                        chunk,
                        raise_on_error,
                        database=database,
                        max_chunk_size=1,
                        retry=retry - 1,
                        force_refresh=True,
                        quiet=True,
                    )
                )
            if raise_on_error:
                raise AssertionError(msg)
            else:
                logging.warning(msg)
        result.extend(content)

    filtered = []

    for article in result:
        if "error" in article:
            if article["error"] == "cannot get document summary":
                logging.error(
                    f"404 error retrieving metadata for article PMID:{article['uid']}: {article['error']}"
                )
                continue
            logging.error(
                f"error retrieving metadata for article PMID:{article['uid']}: {article['error']}"
            )
        else:
            filtered.append(article)

    return filtered


def get_pubmed_metadata(id_list: list[str], **kwargs) -> list[dict]:
    id_list = list(set(str(i) for i in id_list))  # remove duplicates

    pubmed_ids = []
    pmc_ids = []
    other = []
    for i in id_list:
        if i.startswith("PMC"):
            pmc_ids.append(i[3:])
        elif re.match(r"^[0-9]+$", i):
            pubmed_ids.append(i)
        else:
            other.append(i)
    if other:
        logging.warning(f"Will not search for metadata for non pubmed/PMC ids: {other}")

    results = _get_pubmed_metadata(pubmed_ids, database="pubmed", **kwargs)
    results.extend(_get_pubmed_metadata(pmc_ids, database="pmc", **kwargs))
    return results


def _normalize_pubmed_metadata(pubmed_data: list[dict], strict=True) -> pd.DataFrame:
    if not pubmed_data:
        return pd.DataFrame(columns=TABLE_INPUT_COLS)
    df = pd.json_normalize(
        pubmed_data,
        record_path="articleids",
        meta=["uid", "pubtype", "source", "title", "pubdate"],
        errors="ignore",
    )
    if not df.shape[0]:
        if not strict:
            # nothing to do, ignorning failed metadata retrieval
            return pd.DataFrame(columns=TABLE_INPUT_COLS)
        raise ValueError("failed to find metadata for artcile ids")
    df["pubtype"] = df.pubtype.fillna("").apply(lambda pubtype: ";".join(pubtype))
    df = pd.pivot_table(
        df.drop_duplicates(),
        index=["uid", "source", "pubtype", "title", "pubdate"],
        columns="idtype",
        values="value",
        aggfunc=lambda s: ";".join(s.dropna().unique()),
    ).reset_index()

    # gets called pmid/pmcid when you fetch from pmc and pubmed/pmc when you fetch from pubmed
    if "pmid" in df.columns and "pubmed" not in df.columns:
        df = df.rename(columns={"pmid": "pubmed"})
    if "pmcid" in df.columns and "pmc" not in df.columns:
        df = df.rename(columns={"pmcid": "pmc"})
    for col in ["doi", "pmc", "pubmed"]:
        if col not in df.columns:
            df[col] = ""
    df = (
        df.fillna("")[["doi", "pmc", "pubmed", "source", "pubtype", "title", "pubdate"]]
        .drop_duplicates(["pubmed"])
        .rename(columns={"pubmed": "pmid", "pmc": "pmcid", "source": "journal"})
    )
    return df


def load_metadata_from_api(
    db_conn: sqlite3.Connection,
    article_ids: list[str],
    strict: bool = True,
):
    if not article_ids:
        # nothing to do
        return
    article_ids = [
        str(i) for i in article_ids if i
    ]  # cast to string in case input was bad
    # update ones where they already exist, insert them if they don't
    current_ids = db_conn.execute("SELECT pmid, pmcid from article_metadata").fetchall()
    existing_pmids = {str(r["pmid"]) for r in current_ids} | {
        r["pmcid"] for r in current_ids
    }

    missing_article_ids = list(set(article_ids) - existing_pmids)

    if not missing_article_ids:
        return

    pubmed_data = get_pubmed_metadata(missing_article_ids, raise_on_error=strict)
    df = _normalize_pubmed_metadata(pubmed_data, strict=strict)
    df["pmid"] = df.pmid.astype(str)  # we expect strings for input pmids

    new_ids = set(df.pmid.astype(str).unique()) | set(df.pmcid.unique())

    final_missing = list(set(missing_article_ids) - new_ids)

    if strict:
        if len(df) == 0:
            raise ValueError(
                f"unable to fetch metadata from api for article_ids: {missing_article_ids}"
            )
    elif final_missing:
        logging.warning(
            f"failed to fetch {len(final_missing)} articles of the requested {len(missing_article_ids)}"
        )
        if len(final_missing) > 10:
            logging.warning(
                f"large number of IDs failed to fetch. Listing them here: {final_missing}"
            )

    for col in TABLE_INPUT_COLS:
        if col not in df.columns:
            df[col] = ""

    # here are some articles w/o pmids, for those we default to their pmcid
    df["pmid"] = df["pmid"].fillna(df["pmcid"])
    df.loc[df.pmid == "", "pmid"] = df["pmcid"]

    add_metadata_to_db(db_conn, df)


def get_metadata(
    ids: list[str], conn: sqlite3.Connection | None = None, strict=False
) -> list[ArticleMetadata]:
    if conn is None:
        db_conn = connect()
    else:
        db_conn = conn

    try:
        load_metadata_from_api(db_conn, ids, strict=strict)
        return get_metadata_from_db(db_conn, ids)
    finally:
        if conn is None:
            db_conn.close()
