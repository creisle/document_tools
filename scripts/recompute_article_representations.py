import argparse
import logging

from biomed_article_converter import convert_format
from tqdm import tqdm

from document_tools.clients import pmc, pubmed_abstracts
from document_tools.db import connect


def _convert(xml: str, source_type: str) -> tuple[str, str]:
    md = convert_format("xml", "md", xml, source_type=source_type)
    text = convert_format("xml", "txt", xml, source_type=source_type)
    return md, text


def _ensure_columns(conn) -> None:
    conn.execute(f"ALTER TABLE {pmc.TABLE_NAME} ADD COLUMN IF NOT EXISTS md TEXT")
    conn.execute(f"ALTER TABLE {pmc.TABLE_NAME} ADD COLUMN IF NOT EXISTS text TEXT")
    conn.execute(f"ALTER TABLE {pubmed_abstracts.TABLE_NAME} ADD COLUMN IF NOT EXISTS md TEXT")
    conn.execute(f"ALTER TABLE {pubmed_abstracts.TABLE_NAME} ADD COLUMN IF NOT EXISTS text TEXT")
    conn.commit()


def _count_rows(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) AS count FROM {table} WHERE xml IS NOT NULL").fetchone()[
        "count"
    ]


def _recompute_pmc(conn, batch_size: int) -> list[str]:
    failures: list[str] = []
    total = _count_rows(conn, pmc.TABLE_NAME)
    last_id = -1
    with tqdm(total=total, desc="PMC", unit="rows", dynamic_ncols=True) as progress:
        while True:
            rows = conn.execute(
                f"SELECT id, pmcid, xml FROM {pmc.TABLE_NAME} WHERE xml IS NOT NULL AND id > %s ORDER BY id LIMIT %s",
                [last_id, batch_size],
            ).fetchall()
            if not rows:
                break
            updates = []
            for row in rows:
                last_id = row["id"]
                try:
                    md, text = _convert(row["xml"], "pmc")
                except Exception:
                    failures.append(row["pmcid"])
                    logging.exception("failed to convert PMC record %s", row["pmcid"])
                    continue
                updates.append((md, text, row["id"]))
            if updates:
                with conn.cursor() as cur:
                    cur.executemany(
                        f"UPDATE {pmc.TABLE_NAME} SET md = %s, text = %s WHERE id = %s", updates
                    )
                conn.commit()
            progress.update(len(rows))
    return failures


def _recompute_pubmed(conn, batch_size: int) -> list[str]:
    failures: list[str] = []
    total = _count_rows(conn, pubmed_abstracts.TABLE_NAME)
    last_pmid = ""
    with tqdm(total=total, desc="PubMed", unit="rows", dynamic_ncols=True) as progress:
        while True:
            rows = conn.execute(
                f"SELECT pmid, xml FROM {pubmed_abstracts.TABLE_NAME} WHERE xml IS NOT NULL AND pmid > %s ORDER BY pmid LIMIT %s",
                [last_pmid, batch_size],
            ).fetchall()
            if not rows:
                break
            updates = []
            for row in rows:
                last_pmid = row["pmid"]
                try:
                    md, text = _convert(row["xml"], "pubmed")
                except Exception:
                    failures.append(row["pmid"])
                    logging.exception("failed to convert PubMed record %s", row["pmid"])
                    continue
                updates.append((md, text, row["pmid"]))
            if updates:
                with conn.cursor() as cur:
                    cur.executemany(
                        f"UPDATE {pubmed_abstracts.TABLE_NAME} SET md = %s, text = %s WHERE pmid = %s",
                        updates,
                    )
                conn.commit()
            progress.update(len(rows))
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recompute Markdown and plain-text representations for all stored PMC and PubMed XML."
    )
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(message)s")
    conn = connect()
    try:
        _ensure_columns(conn)
        pmc_failures = _recompute_pmc(conn, args.batch_size)
        pubmed_failures = _recompute_pubmed(conn, args.batch_size)
    finally:
        conn.close()

    if pmc_failures or pubmed_failures:
        logging.warning(
            "completed with conversion failures: PMC=%d, PubMed=%d",
            len(pmc_failures),
            len(pubmed_failures),
        )
        if pmc_failures:
            logging.warning("PMC failures: %s", ", ".join(pmc_failures))
        if pubmed_failures:
            logging.warning("PubMed failures: %s", ", ".join(pubmed_failures))
    else:
        logging.info("recomputed all PMC and PubMed Markdown/text representations")


if __name__ == "__main__":
    main()
