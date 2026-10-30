from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from document_tools.clients import pmc_aws

DATA = Path(__file__).parent.parent / "data" / "api"
REAL_PMC_XML = DATA / "pmc_PMC8279135.xml"


class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchall(self):
        return self.rows


class _RecordingConnection:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []
        self.closed = False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return _Result(self.rows)

    def close(self):
        self.closed = True


class _Body:
    def __init__(self, content: bytes):
        self._content = content

    def read(self):
        return self._content


class _Paginator:
    def paginate(self, **kwargs):
        return [
            {
                "Contents": [
                    {
                        "Key": (
                            "inventory-reports/pmc-oa-opendata/metadata/"
                            "2026-02-22T01-00Z/manifest.json"
                        )
                    }
                ]
            }
        ]


class _ListingS3Client:
    def __init__(self, inventory: bytes):
        self.inventory = inventory
        self.get_object_calls = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _Paginator()

    def get_object(self, **kwargs):
        self.get_object_calls.append(kwargs)
        return {"Body": _Body(self.inventory)}


class _ObjectS3Client:
    def __init__(self, content: bytes):
        self.content = content
        self.calls = []

    def get_object(self, **kwargs):
        self.calls.append(kwargs)
        return {"Body": _Body(self.content)}


def test_parse_s3_url_for_real_pmc_object_path():
    bucket, key = pmc_aws.parse_s3_url("s3://pmc-oa-opendata/PMC8279135.1/PMC8279135.1.xml")

    assert bucket == "pmc-oa-opendata"
    assert key == "PMC8279135.1/PMC8279135.1.xml"


def test_parse_virtual_hosted_s3_url():
    bucket, key = pmc_aws.parse_s3_url(
        "https://pmc-oa-opendata.s3.amazonaws.com/PMC8279135.1/PMC8279135.1.xml"
    )

    assert bucket == "pmc-oa-opendata"
    assert key == "PMC8279135.1/PMC8279135.1.xml"


def test_parse_s3_url_rejects_non_s3_url():
    with pytest.raises(ValueError, match="Unsupported or invalid S3 URL format"):
        pmc_aws.parse_s3_url("https://example.org/PMC8279135.xml")


def test_sync_get_aws_object_reads_recorded_real_pmc_xml(monkeypatch):
    xml = REAL_PMC_XML.read_bytes()
    client = _ObjectS3Client(xml)
    monkeypatch.setattr(pmc_aws, "s3_client", client)
    pmc_aws.sync_get_aws_object.cache_clear()

    result = pmc_aws.sync_get_aws_object("PMC8279135.1/PMC8279135.1.xml")

    assert result == xml.decode("utf-8")
    assert "<article" in result
    assert "34307865" in result
    assert client.calls == [{"Bucket": "pmc-oa-opendata", "Key": "PMC8279135.1/PMC8279135.1.xml"}]
    pmc_aws.sync_get_aws_object.cache_clear()


def test_get_objects_from_keys_deduplicates_keys(monkeypatch):
    metadata = (DATA / "pmc_aws_metadata_PMC8279135.1.json").read_text()
    calls = []

    def fake_get(key):
        calls.append(key)
        return metadata

    monkeypatch.setattr(pmc_aws, "sync_get_aws_object", fake_get)
    key = "metadata/PMC8279135.1.json"

    result = asyncio.run(pmc_aws.get_objects_from_keys([key, key], concurrency_limit=2))

    assert result == {key: metadata}
    assert calls == [key]


def test_fetch_listing_parses_recorded_inventory(monkeypatch):
    manifest = (DATA / "pmc_aws_manifest.json").read_text()
    inventory = (DATA / "pmc_aws_inventory.csv.gz").read_bytes()
    client = _ListingS3Client(inventory)

    monkeypatch.setattr(pmc_aws, "s3_client", client)
    monkeypatch.setattr(pmc_aws, "sync_get_aws_object", lambda key: manifest)

    result = pmc_aws.fetch_listing()

    assert list(result["pmcid"]) == ["PMC8267076", "PMC8267077", "PMC8267079"]
    assert set(result["version"].astype(str)) == {"1"}
    assert list(result["Key"]) == [
        "metadata/PMC8267076.1.json",
        "metadata/PMC8267077.1.json",
        "metadata/PMC8267079.1.json",
    ]
    assert client.get_object_calls == [
        {
            "Bucket": "pmc-oa-opendata",
            "Key": "inventory-reports/pmc-oa-opendata/metadata/data/sample.csv.gz",
        }
    ]


def test_load_listing_reads_recorded_local_inventory(monkeypatch, tmp_path):
    listing = tmp_path / "aws_listing.csv.gz"
    pd.DataFrame(
        [
            {
                "Bucket": "pmc-oa-opendata",
                "Key": "metadata/PMC8279135.1.json",
                "LastModifiedDate": "2026-02-22T09:48:18.000Z",
                "ETag": "fixture",
                "pmcid": "PMC8279135",
                "version": "1",
            }
        ]
    ).to_csv(listing, index=False, compression="gzip")

    monkeypatch.setattr(pmc_aws, "LISTING", str(listing))
    monkeypatch.setattr(
        pmc_aws,
        "fetch_listing",
        lambda: pytest.fail("fetch_listing should not be called when LISTING exists"),
    )
    pmc_aws.load_listing.cache_clear()

    result = pmc_aws.load_listing()

    assert result.loc[0, "pmcid"] == "PMC8279135"
    assert result.loc[0, "Key"] == "metadata/PMC8279135.1.json"
    pmc_aws.load_listing.cache_clear()


def test_get_xml_files_from_fully_cached_real_record(monkeypatch):
    metadata_key = "metadata/PMC8279135.1.json"
    xml_key = "PMC8279135.1/PMC8279135.1.xml"
    metadata = (DATA / "pmc_aws_metadata_PMC8279135.1.json").read_text()
    xml = REAL_PMC_XML.read_text()

    listing = pd.DataFrame(
        [
            {
                "Bucket": "pmc-oa-opendata",
                "Key": metadata_key,
                "LastModifiedDate": "2026-02-22T09:48:18.000Z",
                "ETag": "fixture",
                "pmcid": "PMC8279135",
                "version": "1",
            }
        ]
    )
    cache = {
        metadata_key: {"key": metadata_key, "bucket": pmc_aws.BUCKET_NAME, "response": metadata},
        xml_key: {"key": xml_key, "bucket": pmc_aws.BUCKET_NAME, "response": xml},
    }

    monkeypatch.setattr(pmc_aws, "load_listing", lambda: listing)
    monkeypatch.setattr(
        pmc_aws,
        "fetch_cached_aws_objects",
        lambda keys, conn=None, chunk_size=200: [cache[k] for k in keys if k in cache],
    )
    monkeypatch.setattr(
        pmc_aws,
        "get_objects_from_keys",
        lambda keys, concurrency_limit=50: pytest.fail("all objects should be cached"),
    )

    result = pmc_aws.get_xml_files(["PMC8279135"])

    assert list(result.columns) == [
        "pmcid",
        "is_pmc_openaccess",
        "is_manuscript",
        "is_historical_ocr",
        "version",
        "license_code",
        "xml",
    ]
    assert len(result) == 1
    row = result.iloc[0]
    assert row["pmcid"] == "PMC8279135"
    assert row["version"] == 1
    assert bool(row["is_pmc_openaccess"]) is True
    assert bool(row["is_manuscript"]) is False
    assert bool(row["is_historical_ocr"]) is False
    assert row["license_code"] == "CC BY"
    assert row["xml"] == xml
    assert "34307865" in row["xml"]


def test_get_xml_files_returns_empty_dataframe_for_unlisted_pmcid(monkeypatch):
    listing = pd.DataFrame(
        [{"Key": "metadata/PMC8279135.1.json", "pmcid": "PMC8279135", "version": "1"}]
    )
    monkeypatch.setattr(pmc_aws, "load_listing", lambda: listing)

    result = pmc_aws.get_xml_files(["PMC99999999"])

    assert result.empty
    assert list(result.columns) == [
        "pmcid",
        "is_pmc_openaccess",
        "is_manuscript",
        "is_historical_ocr",
        "version",
        "license_code",
        "xml",
    ]


def test_parse_s3_url():
    assert pmc_aws.parse_s3_url("s3://pmc-oa-opendata/foo/bar.xml") == (
        "pmc-oa-opendata",
        "foo/bar.xml",
    )


def test_parse_s3_https_url():
    assert pmc_aws.parse_s3_url("https://pmc-oa-opendata.s3.amazonaws.com/foo/bar.xml") == (
        "pmc-oa-opendata",
        "foo/bar.xml",
    )


def test_parse_s3_url_rejects_invalid_url():
    with pytest.raises(ValueError, match="Unsupported or invalid S3 URL"):
        pmc_aws.parse_s3_url("https://example.com/file.xml")


def test_init_tables_creates_table_and_index():
    conn = _RecordingConnection()

    pmc_aws.init_tables(conn)

    assert len(conn.calls) == 2

    assert "CREATE TABLE IF NOT EXISTS aws_object_cache" in conn.calls[0][0]
    assert "UNIQUE (bucket, key)" in conn.calls[0][0]

    assert (
        conn.calls[1][0] == "CREATE INDEX IF NOT EXISTS "
        "idx_aws_object_cache_key "
        "ON aws_object_cache(key)"
    )


@pytest.mark.parametrize(("read_only", "should_init"), [(False, True), (True, False)])
def test_connect_initializes_tables_only_for_writable_connections(
    monkeypatch, read_only, should_init
):
    conn = Mock()

    db_connect = Mock(return_value=conn)
    init_tables = Mock()

    monkeypatch.setattr(pmc_aws, "db_connect", db_connect)
    monkeypatch.setattr(pmc_aws, "init_tables", init_tables)

    result = pmc_aws.connect(read_only=read_only, foo="bar")

    assert result is conn

    db_connect.assert_called_once_with(read_only=read_only, foo="bar")

    if should_init:
        init_tables.assert_called_once_with(conn)
    else:
        init_tables.assert_not_called()


def test_fetch_cached_aws_objects_chunks_queries():
    conn = _RecordingConnection([{"key": "a", "bucket": pmc_aws.BUCKET_NAME, "response": "value"}])

    pmc_aws.fetch_cached_aws_objects(["a", "b", "c"], conn=conn, chunk_size=2)

    assert len(conn.calls) == 2

    assert conn.calls[0][1] == ["a", "b", pmc_aws.BUCKET_NAME]
    assert conn.calls[1][1] == ["c", pmc_aws.BUCKET_NAME]

    assert conn.closed is False


def test_fetch_cached_aws_objects_manages_connection(monkeypatch):
    conn = _RecordingConnection()

    monkeypatch.setattr(pmc_aws, "connect", lambda: conn)

    pmc_aws.fetch_cached_aws_objects(["a"])

    assert conn.closed is True


def test_add_aws_objects_to_cache_skips_existing_and_duplicates(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(
        pmc_aws,
        "fetch_cached_aws_objects",
        lambda keys, db_conn: [
            {"key": "existing", "bucket": pmc_aws.BUCKET_NAME, "response": "cached"}
        ],
    )

    captured = {}

    def fake_append(df, table, db_conn, conflict_columns):
        captured["df"] = df.copy()
        captured["table"] = table
        captured["conn"] = db_conn
        captured["conflict_columns"] = conflict_columns

    monkeypatch.setattr(pmc_aws, "append_df_to_sql", fake_append)

    pmc_aws.add_aws_objects_to_cache(
        [
            {"key": "existing", "bucket": pmc_aws.BUCKET_NAME, "response": "old"},
            {"key": "new", "bucket": pmc_aws.BUCKET_NAME, "response": "first"},
            {"key": "new", "bucket": pmc_aws.BUCKET_NAME, "response": "second"},
        ],
        conn=conn,
    )

    assert captured["df"]["key"].tolist() == ["new"]
    assert captured["df"]["response"].tolist() == ["first"]

    assert captured["table"] == pmc_aws.REQ_CACHE_TABLE
    assert captured["conflict_columns"] == ["bucket", "key"]


def test_add_aws_objects_to_cache_retries(monkeypatch):
    conn = Mock()

    monkeypatch.setattr(pmc_aws, "fetch_cached_aws_objects", lambda keys, db_conn: [])

    append = Mock(side_effect=[RuntimeError("temporary"), None])

    monkeypatch.setattr(pmc_aws, "append_df_to_sql", append)

    pmc_aws.add_aws_objects_to_cache(
        [{"key": "a", "bucket": pmc_aws.BUCKET_NAME, "response": "value"}], conn=conn, retries=1
    )

    assert append.call_count == 2


def test_sync_get_aws_object(monkeypatch):
    body = Mock()
    body.read.return_value = b"hello"

    client = Mock()
    client.get_object.return_value = {"Body": body}

    monkeypatch.setattr(pmc_aws, "s3_client", client)

    pmc_aws.sync_get_aws_object.cache_clear()

    result = pmc_aws.sync_get_aws_object("path/file.xml")

    assert result == "hello"

    client.get_object.assert_called_once_with(Bucket=pmc_aws.BUCKET_NAME, Key="path/file.xml")


def test_get_objects_from_keys_deduplicates_and_preserves_mapping(monkeypatch):
    async def fake_download(key, semaphore, loop):
        if key == "slow":
            await asyncio.sleep(0.01)

        return f"value:{key}"

    monkeypatch.setattr(pmc_aws, "download_aws_object", fake_download)

    result = asyncio.run(pmc_aws.get_objects_from_keys(["slow", "fast", "slow"]))

    assert result == {"slow": "value:slow", "fast": "value:fast"}


def test_fetch_listing_raises_when_no_manifest_found(monkeypatch):
    paginator = Mock()
    paginator.paginate.return_value = [{"Contents": [{"Key": "not-json.txt"}]}, {}]

    client = Mock()
    client.get_paginator.return_value = paginator

    monkeypatch.setattr(pmc_aws, "s3_client", client)

    with pytest.raises(FileNotFoundError, match="metadata manifest"):
        pmc_aws.fetch_listing()


def test_fetch_listing_uses_latest_manifest_and_latest_pmc_version(monkeypatch):
    paginator = Mock()
    paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": ("inventory-reports/pmc-oa-opendata/metadata/2025.json")},
                {"Key": ("inventory-reports/pmc-oa-opendata/metadata/2026.json")},
            ]
        }
    ]

    client = Mock()
    client.get_paginator.return_value = paginator

    manifest = {"fileSchema": "Bucket,Key", "files": [{"key": "inventory/data.csv.gz"}]}

    monkeypatch.setattr(pmc_aws, "sync_get_aws_object", lambda key: json.dumps(manifest))

    csv = (
        b"pmc-oa-opendata,"
        b"oa_package/PMC1.1/file.xml\n"
        b"pmc-oa-opendata,"
        b"oa_package/PMC1.2/file.xml\n"
        b"pmc-oa-opendata,"
        b"oa_package/PMC2.1/file.xml\n"
    )

    compressed = gzip.compress(csv)

    client.get_object.return_value = {"Body": Mock(read=Mock(return_value=compressed))}

    monkeypatch.setattr(pmc_aws, "s3_client", client)

    result = pmc_aws.fetch_listing()

    assert set(result["pmcid"]) == {"PMC1", "PMC2"}

    pmc1 = result[result.pmcid == "PMC1"].iloc[0]

    assert pmc1["version"] == "2"

    assert client.get_object.call_args.kwargs == {
        "Bucket": pmc_aws.BUCKET_NAME,
        "Key": "inventory/data.csv.gz",
    }


def test_load_listing_reads_cached_file(monkeypatch):
    pmc_aws.load_listing.cache_clear()

    monkeypatch.setattr(pmc_aws.os.path, "exists", lambda path: True)

    expected = pd.DataFrame({"pmcid": ["PMC1"]})

    read_csv = Mock(return_value=expected)

    monkeypatch.setattr(pmc_aws.pd, "read_csv", read_csv)

    result = pmc_aws.load_listing()

    pd.testing.assert_frame_equal(result, expected)

    read_csv.assert_called_once_with(pmc_aws.LISTING)


def test_load_listing_fetches_and_writes_when_missing(monkeypatch):
    pmc_aws.load_listing.cache_clear()

    monkeypatch.setattr(pmc_aws.os.path, "exists", lambda path: False)

    expected = pd.DataFrame({"pmcid": ["PMC1"]})

    monkeypatch.setattr(pmc_aws, "fetch_listing", lambda: expected)

    to_csv = Mock()
    expected.to_csv = to_csv

    result = pmc_aws.load_listing()

    assert result is expected

    to_csv.assert_called_once_with(pmc_aws.LISTING, index=False)


def test_is_listing_expired_none_is_false():
    assert pmc_aws.is_listing_expired(None) is False


def test_is_listing_expired_rejects_invalid_date():
    with pytest.raises(AssertionError):
        pmc_aws.is_listing_expired("not-a-date")


def test_convert_s3_to_https():
    result = pmc_aws.convert_s3_to_https("s3://pmc-oa-opendata/path/file.xml")

    assert result == ("https://pmc-oa-opendata.s3.amazonaws.com/path/file.xml")


def test_get_xml_files_returns_empty_frame_when_pmcids_not_listed(monkeypatch):
    listing = pd.DataFrame({"pmcid": ["PMC1"], "Key": ["metadata/PMC1.json"]})

    monkeypatch.setattr(pmc_aws, "load_listing", lambda: listing)

    result = pmc_aws.get_xml_files(["PMC999"])

    assert result.empty

    assert result.columns.tolist() == [
        "pmcid",
        "is_pmc_openaccess",
        "is_manuscript",
        "is_historical_ocr",
        "version",
        "license_code",
        "xml",
    ]


def test_get_xml_files_rejects_empty_ids():
    with pytest.raises(AssertionError):
        pmc_aws.get_xml_files([])


def test_get_xml_files_expire_after_not_implemented():
    with pytest.raises(NotImplementedError, match="updating old cached records"):
        pmc_aws.get_xml_files(["PMC1"], expire_after="2025-01-01")
