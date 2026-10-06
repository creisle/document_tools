#!/usr/bin/env python3
import argparse
import json
import sqlite3
from pathlib import Path

from psycopg.types.json import Jsonb
from tqdm import tqdm

from document_tools.clients import pmc
from document_tools.clients import pubmed_abstracts as abstracts
from document_tools.clients import pubmed_metadata as metadata
from document_tools.clients.clinical_trials import create_db_table as init_trial_table
from document_tools.db import connect
from document_tools.db.aws import init_tables as init_aws_tables


def rows(conn: sqlite3.Connection, table: str):
    conn.row_factory = sqlite3.Row
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return []
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


def batched(items, batch_size):
    for start in range(0, len(items), batch_size):
        yield items[start : start + batch_size]


def execute_batches(dest, sql, values, *, table, batch_size):
    if not values:
        return

    with tqdm(total=len(values), desc=table, unit="rows", dynamic_ncols=True) as progress:
        for batch in batched(values, batch_size):
            with dest.cursor() as cur:
                cur.executemany(sql, batch)
            progress.update(len(batch))


def migrate_articles(path: Path, dest, batch_size: int):
    source = sqlite3.connect(path)
    try:
        abstracts.create_db_table(dest)
        metadata.create_db_table(dest)
        pmc.create_db_table(dest)

        abstract_rows = rows(source, abstracts.TABLE_NAME)
        execute_batches(
            dest,
            f"""INSERT INTO {abstracts.TABLE_NAME}
            (pmid, xml, text, md, last_updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (pmid) DO UPDATE SET
                xml = EXCLUDED.xml,
                text = EXCLUDED.text,
                md = EXCLUDED.md,
                last_updated_at = EXCLUDED.last_updated_at""",
            [
                (r["pmid"], r["xml"], r["text"], r.get("md"), r["last_updated_at"])
                for r in abstract_rows
            ],
            table=abstracts.TABLE_NAME,
            batch_size=batch_size,
        )

        metadata_rows = rows(source, metadata.TABLE_NAME)
        execute_batches(
            dest,
            f"""INSERT INTO {metadata.TABLE_NAME}
            (doi, journal, pmcid, pmid, pubdate, pubtype, title, last_updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (pmid) DO UPDATE SET
                doi = EXCLUDED.doi,
                journal = EXCLUDED.journal,
                pmcid = EXCLUDED.pmcid,
                pubdate = EXCLUDED.pubdate,
                pubtype = EXCLUDED.pubtype,
                title = EXCLUDED.title,
                last_updated_at = EXCLUDED.last_updated_at""",
            [
                (
                    r["doi"],
                    r["journal"],
                    r["pmcid"],
                    r["pmid"],
                    r["pubdate"],
                    r["pubtype"],
                    r["title"],
                    r["last_updated_at"],
                )
                for r in metadata_rows
            ],
            table=metadata.TABLE_NAME,
            batch_size=batch_size,
        )

        pmc_rows = rows(source, pmc.TABLE_NAME)
        execute_batches(
            dest,
            f"""INSERT INTO {pmc.TABLE_NAME}
            (pmcid, version, is_historical_ocr, is_manuscript, is_pmc_openaccess,
             license_code, xml, md, last_updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (pmcid, is_manuscript, is_historical_ocr) DO UPDATE SET
                version = EXCLUDED.version,
                is_pmc_openaccess = EXCLUDED.is_pmc_openaccess,
                license_code = EXCLUDED.license_code,
                xml = EXCLUDED.xml,
                md = EXCLUDED.md,
                last_updated_at = EXCLUDED.last_updated_at""",
            [
                (
                    r["pmcid"],
                    r["version"],
                    bool(r["is_historical_ocr"]),
                    bool(r["is_manuscript"]),
                    bool(r["is_pmc_openaccess"]),
                    r["license_code"],
                    r["xml"],
                    r.get("md"),
                    r["last_updated_at"],
                )
                for r in pmc_rows
            ],
            table=pmc.TABLE_NAME,
            batch_size=batch_size,
        )

        return {
            abstracts.TABLE_NAME: len(abstract_rows),
            metadata.TABLE_NAME: len(metadata_rows),
            pmc.TABLE_NAME: len(pmc_rows),
        }
    finally:
        source.close()


def migrate_trials(path: Path, dest, batch_size: int):
    source = sqlite3.connect(path)
    try:
        init_trial_table(dest)
        trial_rows = rows(source, "trial_document")

        # SQLite may contain historical duplicate rows. Keep the newest row per NCT ID.
        latest = {}
        for r in tqdm(
            trial_rows, desc="trial_document deduplicate", unit="rows", dynamic_ncols=True
        ):
            key = r["nct_id"].upper()
            current = latest.get(key)
            if current is None or (r["last_updated_at"], r["id"]) > (
                current["last_updated_at"],
                current["id"],
            ):
                latest[key] = r

        execute_batches(
            dest,
            """INSERT INTO trial_document
            (text, nct_id, overall_status, intervention_type, age, sex,
             json_data, last_updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (nct_id) DO UPDATE SET
                text = EXCLUDED.text,
                overall_status = EXCLUDED.overall_status,
                intervention_type = EXCLUDED.intervention_type,
                age = EXCLUDED.age,
                sex = EXCLUDED.sex,
                json_data = EXCLUDED.json_data,
                last_updated_at = EXCLUDED.last_updated_at""",
            [
                (
                    r["text"],
                    r["nct_id"].upper(),
                    r["overall_status"],
                    r["intervention_type"],
                    r["age"],
                    r["sex"],
                    Jsonb(json.loads(r["json_data"])),
                    r["last_updated_at"],
                )
                for r in latest.values()
            ],
            table="trial_document",
            batch_size=batch_size,
        )
        return {"trial_document": len(latest)}
    finally:
        source.close()


def migrate_aws(path: Path, dest, batch_size: int):
    source = sqlite3.connect(path)
    try:
        init_aws_tables(dest)
        aws_rows = rows(source, "aws_object_cache")
        execute_batches(
            dest,
            """INSERT INTO aws_object_cache
            (bucket, key, response, last_updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (bucket, key) DO UPDATE SET
                response = EXCLUDED.response,
                last_updated_at = EXCLUDED.last_updated_at""",
            [(r["bucket"], r["key"], r["response"], r["last_updated_at"]) for r in aws_rows],
            table="aws_object_cache",
            batch_size=batch_size,
        )
        return {"aws_object_cache": len(aws_rows)}
    finally:
        source.close()


def main():
    parser = argparse.ArgumentParser(
        description="Migrate document_tools SQLite tables to PostgreSQL"
    )
    parser.add_argument("--articles-db", type=Path)
    parser.add_argument("--trials-db", type=Path)
    parser.add_argument("--aws-db", type=Path)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1000,
        help="Rows written to PostgreSQL per batch (default: 1000)",
    )
    args = parser.parse_args()

    if not any([args.articles_db, args.trials_db, args.aws_db]):
        parser.error("provide at least one SQLite database path")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    dest = connect()
    try:
        results = {}
        if args.articles_db:
            results.update(migrate_articles(args.articles_db, dest, args.batch_size))
        if args.trials_db:
            results.update(migrate_trials(args.trials_db, dest, args.batch_size))
        if args.aws_db:
            results.update(migrate_aws(args.aws_db, dest, args.batch_size))

        print("Migration complete")
        for table, count in results.items():
            actual = dest.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"]
            print(f"{table}: migrated source rows={count:,}; PostgreSQL rows={actual:,}")
    finally:
        dest.close()


if __name__ == "__main__":
    main()
