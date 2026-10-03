import asyncio
import io
import json
import logging
import os
import re
import sqlite3
from datetime import datetime
from functools import lru_cache
from typing import TypedDict, cast
from urllib.parse import urlparse

import boto3
import pandas as pd
from botocore import UNSIGNED
from botocore.config import Config
from tqdm.auto import tqdm

from ..util import append_df_to_sql
from .ncbi_util import BASE_DATA_FOLDER

BUCKET_NAME = "pmc-oa-opendata"
LISTING = os.path.join(BASE_DATA_FOLDER, "pmc", "aws", "aws_listing.csv.gz")
PMC_FILES_TABLE = "pmc_files"
REQ_CACHE_TABLE = "aws_object_cache"
DB_FILE = os.path.join(BASE_DATA_FOLDER, "pmc", "aws", "pmc_aws.sqlite")
# 1. Initialize a completely standard stable boto3 client with UNSIGNED configuration
unsigned_config = Config(signature_version=UNSIGNED)
s3_client = boto3.client("s3", region_name="us-east-1", config=unsigned_config)


class AwsObjectCacheInput(TypedDict):
    bucket: str
    key: str
    response: str


class AwsObjectCacheRow(AwsObjectCacheInput):
    id: int
    last_updated_at: str


def parse_s3_url(s3_url) -> tuple[str, str]:
    # Parse the URL
    parsed_url = urlparse(s3_url)

    # Handle s3:// protocol
    if parsed_url.scheme == "s3":
        bucket = parsed_url.netloc
        key = parsed_url.path.lstrip("/")

    # Handle https:// virtual-hosted style (bucket.s3.amazonaws.com)
    elif parsed_url.netloc.endswith("amazonaws.com"):
        bucket = parsed_url.netloc.split(".s3")[0]
        key = parsed_url.path.lstrip("/")

    else:
        raise ValueError("Unsupported or invalid S3 URL format")
    return bucket, key
    # # Fetch the object from S3
    # response = s3_client.get_object(Bucket=bucket, Key=key)

    # # Read and return the body content (e.g., text or bytes)
    # return response["Body"].read()


def init_tables(conn: sqlite3.Connection):
    conn.execute(f"""\
CREATE TABLE IF NOT EXISTS {REQ_CACHE_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket VARCHAR NOT NULL,
    key VARCHAR NOT NULL,
    response VARCHAR NOT NULL,
    last_updated_at VARCHAR NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")

    for field in ["bucket", "key"]:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{REQ_CACHE_TABLE}_{field} ON {REQ_CACHE_TABLE}({field})"
        )


def connect(db_file=DB_FILE, read_only=False, **kwargs) -> sqlite3.Connection:
    needs_init = not os.path.exists(db_file)
    if read_only and needs_init:
        raise AssertionError(f"DB sqlite file does not exist: {db_file}")
    if read_only:
        db_file = f"file:{db_file}?mode=ro"
        kwargs["uri"] = True
    db_conn = sqlite3.connect(db_file, **kwargs)
    db_conn.row_factory = sqlite3.Row

    if needs_init:
        init_tables(db_conn)
    return db_conn


def fetch_cached_aws_objects(
    file_keys: list[str], conn: sqlite3.Connection | None = None, chunk_size: int = 200
) -> list[AwsObjectCacheRow]:

    if conn is not None:
        db_conn = conn
    else:
        db_conn = connect(read_only=True)

    result: list[AwsObjectCacheRow] = []
    try:
        for chunk_i in range(0, len(file_keys), chunk_size):
            chunk = file_keys[chunk_i : chunk_i + chunk_size]
            param_list = ", ".join([f":param{i}" for i in range(len(chunk))])
            recs = db_conn.execute(
                f"SELECT * FROM {REQ_CACHE_TABLE} WHERE key IN ({param_list}) AND bucket = :param{len(chunk)}",
                chunk + [BUCKET_NAME],
            ).fetchall()
            result.extend([cast(AwsObjectCacheRow, dict(r)) for r in recs])
    finally:
        if conn is None:
            db_conn.close()

    return result


def add_aws_objects_to_cache(
    responses: list[AwsObjectCacheInput],
    conn: sqlite3.Connection | None = None,
    retries=3,
) -> None:

    if conn is not None:
        db_conn = conn
    else:
        db_conn = connect()

    try:
        skip_keys = {
            r["key"]
            for r in fetch_cached_aws_objects([r["key"] for r in responses], db_conn)
        }

        insert_df = pd.DataFrame.from_records(responses)[["key", "response", "bucket"]]
        insert_df = insert_df[~insert_df["key"].isin(skip_keys)]
        insert_df = insert_df.drop_duplicates(["key", "bucket"])
        append_df_to_sql(insert_df, REQ_CACHE_TABLE, db_conn)
    except:
        if retries > 0:
            return add_aws_objects_to_cache(responses, db_conn, retries - 1)
        raise
    finally:
        if conn is None:
            db_conn.close()


@lru_cache(maxsize=4096)
def sync_get_aws_object(file_key) -> str:
    """Pure synchronous Boto3 function to pull the JSON data."""
    response = s3_client.get_object(Bucket=BUCKET_NAME, Key=file_key)
    data = response["Body"].read().decode("utf-8")
    return data


async def download_aws_object(key, semaphore, loop):
    """Offloads the blocking S3 download to a background worker thread."""
    async with semaphore:
        # Offloads sync_get_json_object to a separate thread pool so the loop doesn't freeze
        return await loop.run_in_executor(None, sync_get_aws_object, key)


def fetch_listing() -> pd.DataFrame:
    """Generates the main inventory table via standard synchronous Boto3 tracking.

    Returns:
        a dataframe with the following columns
        - pmcid: PMC ID
        - version: the version of this PMC file (will be lastest)
        - Key: the aws key for this file
        - Bucket: the aws bucket
        - LastModifiedDate
        - ETag
    """
    prefix_path = "inventory-reports/pmc-oa-opendata/metadata/"
    paginator = s3_client.get_paginator("list_objects_v2")
    page_iterator = paginator.paginate(Bucket=BUCKET_NAME, Prefix=prefix_path)

    logging.info(f"Listing contents for: s3://{BUCKET_NAME}/{prefix_path}\n")

    metadata_files = []
    for page in page_iterator:
        if "Contents" in page:
            metadata_files.extend(
                [c["Key"] for c in page["Contents"] if c["Key"].endswith(".json")]
            )

    if not metadata_files:
        logging.error("No files found or prefix path does not exist.")
        raise FileNotFoundError("Could not find metadata manifest configuration.")

    metadata_path = max(metadata_files)
    manifest_data = json.loads(sync_get_aws_object(metadata_path))

    schema_string = manifest_data.get("fileSchema", "")
    column_names = (
        [col.strip() for col in schema_string.split(",")] if schema_string else None
    )

    csv_keys = [file_info["key"] for file_info in manifest_data.get("files", [])]
    logging.info(f"Found {len(csv_keys)} inventory CSV files to process.")

    df_list: list[pd.DataFrame] = []
    for i, csv_key in enumerate(csv_keys, 1):
        logging.info(f"Streaming file {i}/{len(csv_keys)}: {csv_key}")

        csv_response = s3_client.get_object(Bucket=BUCKET_NAME, Key=csv_key)
        csv_bytes = csv_response["Body"].read()

        temp_df = pd.read_csv(
            io.BytesIO(csv_bytes),
            compression="gzip",
            header=None,
            names=column_names,
        )
        df_list.append(temp_df)

    final_df = pd.concat(df_list, ignore_index=True)
    final_df["pmcid"] = final_df["Key"].str.extract(r"/(PMC\d+)")
    final_df["version"] = final_df["Key"].str.extract(r"/PMC\d+\.(\d+)")
    final_df = final_df.sort_values(["version"])
    final_df = final_df.drop_duplicates(["pmcid"])
    return final_df


async def get_objects_from_keys(
    keys: list[str], concurrency_limit=50
) -> dict[str, str]:
    logging.debug(f"Fetching JSON metadata files for {len(keys)} PMCIDs")

    loop = asyncio.get_running_loop()
    sem = asyncio.Semaphore(concurrency_limit)

    dedup_keys = []
    seen = set()
    for k in keys:
        if k in seen:
            continue
        dedup_keys.append(k)
        seen.add(k)

    # 1. Build the list of task executions
    tasks = [download_aws_object(k, sem, loop) for k in dedup_keys]

    meta = []

    # 2. Use a standard tqdm progress bar container manually
    with tqdm(total=len(tasks), desc="Downloading PMC Metadata") as pbar:
        # 3. asyncio.as_completed yields tasks immediately as they finish
        for future in asyncio.as_completed(tasks):
            result = await future
            meta.append(result)
            pbar.update(1)  # <--- This forces the progress bar to increment smoothly

    # add aws_pmc_metadata files to cache
    return {k: m for k, m in zip(dedup_keys, meta)}


def convert_s3_to_https(s3_url):
    parsed = urlparse(s3_url)
    key = parsed.path.lstrip("/")
    return f"https://{BUCKET_NAME}://{key}"


@lru_cache(maxsize=10)
def load_listing() -> pd.DataFrame:
    if os.path.exists(LISTING):
        logging.info(f"reading: {LISTING}")
        df = pd.read_csv(LISTING)
    else:
        # Standard synchronous execution to compile the file manifest mapping
        df = fetch_listing()
        df.to_csv(LISTING, index=False)
    return df


def is_listing_expired(expire_after: str | None = None) -> bool:
    assert expire_after is None or re.match(r"^\d{4}-\d\d-\d\d$", expire_after)
    if expire_after is None:
        return False
    timestamp = os.path.getmtime(LISTING)

    # Convert to standard readable datetime object
    modification_time = datetime.fromtimestamp(timestamp)
    return str(modification_time)[:10] > expire_after


# def get_xml_urls(conn: sqlite3.Connection, pmcids: list[str])
def get_xml_files(pmcids: list[str], expire_after: str | None = None) -> pd.DataFrame:
    """
    Returns a dataframe with the following columns
        - pmcid: str
        - version: str
        - is_historical_ocr: bool
        - is_manuscript: bool
        - is_pmc_openaccess: bool
        - license_code: str
        - xml: str
    """
    return_cols = [
        "pmcid",
        "is_pmc_openaccess",
        "is_manuscript",
        "is_historical_ocr",
        "version",
        "license_code",
        "xml",
    ]
    assert len(pmcids) > 0
    if expire_after is not None:
        raise NotImplementedError(
            "need to deal with updating old cached records too still"
        )
    if is_listing_expired(expire_after):
        list_df = fetch_listing()
        list_df.to_csv(LISTING, index=False)
    else:
        list_df = load_listing()
    print(list_df)
    print(list_df.columns)
    list_df = list_df[list_df.pmcid.isin(pmcids)]
    if len(list_df) == 0:
        return pd.DataFrame(columns=return_cols)
    # now fetch the metadata files for each row
    keys: list[str] = list(list_df["Key"].unique())
    cached_objects = fetch_cached_aws_objects(keys)
    missing_keys = list(set(keys) - {c["key"] for c in cached_objects})
    if missing_keys:
        missing = asyncio.run(get_objects_from_keys(missing_keys))
        rows: list[AwsObjectCacheInput] = []
        for k, response in missing.items():
            rows.append(
                {
                    "key": k,
                    "bucket": BUCKET_NAME,
                    "response": response,
                }
            )
        add_aws_objects_to_cache(rows)
        cached_objects += fetch_cached_aws_objects(missing_keys)

    meta_df = pd.DataFrame.from_records(cached_objects)

    def get_xml_url(response):
        resp = json.loads(response)
        return parse_s3_url(resp["xml_url"])[1]

    meta_df["xml_key"] = meta_df.response.map(get_xml_url)  # pyright: ignore[reportArgumentType]
    xml_keys: list[str] = list(meta_df.xml_key.unique())

    cached_xml_objects = fetch_cached_aws_objects(xml_keys)
    missing_xml_keys = list(set(xml_keys) - {o["key"] for o in cached_xml_objects})
    if missing_xml_keys:
        missing = asyncio.run(get_objects_from_keys(missing_xml_keys))
        rows: list[AwsObjectCacheInput] = []
        for k, response in missing.items():
            rows.append(
                {
                    "key": k,
                    "bucket": BUCKET_NAME,
                    "response": response,
                }
            )
        add_aws_objects_to_cache(rows)
        cached_xml_objects += fetch_cached_aws_objects(missing_keys)

    xml_df = (
        pd.DataFrame.from_records(cached_xml_objects)
        .rename(columns={"key": "xml_key"})
        .rename(columns={"response": "xml"})
    )
    xml_df = xml_df.merge(meta_df[["xml_key", "response"]])
    xml_df["response"] = xml_df.response.map(json.loads)
    xml_df = pd.json_normalize(xml_df.to_dict("records"))  # type: ignore
    xml_df = xml_df.rename(
        columns={c: c.replace("response.", "") for c in xml_df.columns}
    )

    return xml_df[return_cols]
