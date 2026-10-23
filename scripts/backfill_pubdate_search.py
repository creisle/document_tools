"""Backfill publication search dates, optionally refetching PubMed date metadata."""

import argparse
import logging

from document_tools.clients.pubmed_dates import normalize_publication_dates
from document_tools.clients.pubmed_metadata import (
    TABLE_NAME,
    _normalize_pubmed_metadata,
    create_db_table,
    get_pubmed_metadata,
)
from document_tools.db import connect
from document_tools.identifiers import doi_to_pmids, normalize_doi
from document_tools.types import DbConnection


def publication_id(row: dict) -> str:
    """Use the stored PMID, falling back to PMCID for PMC-only articles."""
    article_id = (row.get("pmid") or "").strip() or (row.get("pmcid") or "").strip()
    if not article_id:
        raise ValueError(
            f"""Metadata ID {row.get("id")} has neither a PMID nor a PMCID.
Backfill its identifiers before refetching publication dates.
Full metadata record: {dict(row)!r}"""
        )
    return article_id


def recover_publication_ids(conn: DbConnection, rows: list[dict]) -> list[dict]:
    """Recover a unique PMID from DOI when both stored identifiers are absent."""
    result = [dict(row) for row in rows]
    missing = []
    for row in result:
        if (row.get("pmid") or "").strip() or (row.get("pmcid") or "").strip():
            continue
        # Fail on unusable local data before issuing any DOI lookup requests.
        if not (row.get("doi") or "").strip():
            publication_id(row)
        try:
            doi = normalize_doi(row["doi"])
        except ValueError as error:
            raise ValueError(f"Invalid recovery DOI. Full metadata record: {row!r}") from error
        missing.append((row, doi))

    by_doi = {}
    owners = {row["pmid"].strip(): row["id"] for row in result if (row.get("pmid") or "").strip()}
    for row, doi in missing:
        if doi not in by_doi:
            # Resolving must not insert a competing PMID row before repairing this one.
            by_doi[doi] = doi_to_pmids(doi, conn, force_refresh=True, cache_results=False)
        matches = by_doi[doi]
        if len(matches) != 1:
            raise ValueError(
                f"""DOI {doi!r} resolved to {len(matches)} PMIDs; expected exactly one: {matches!r}.
Full metadata record: {row!r}"""
            )
        pmid = matches[0]
        conflict = conn.execute(
            f"SELECT * FROM {TABLE_NAME} WHERE pmid = %s AND id <> %s", (pmid, row["id"])
        ).fetchone()
        if conflict is not None or pmid in owners:
            raise ValueError(
                f"""Recovered PMID {pmid} already belongs to another metadata row.
Full metadata record: {row!r}
Conflicting record: {dict(conflict) if conflict is not None else owners[pmid]!r}
Resolve the duplicate records before resuming the backfill."""
            )
        owners[pmid] = row["id"]
        row["pmid"] = pmid
        logging.info("Recovered PMID %s from DOI %s for metadata ID %s", pmid, doi, row["id"])
    return result


def refetch_publication_dates(rows: list[dict]) -> dict[str, tuple[str | None, str | None]]:
    """Fetch both raw dates for existing PMID/PMCID keys, bypassing HTTP cache."""
    # Validate the entire batch before issuing any requests.
    ids = [publication_id(row) for row in rows]
    if not ids:
        return {}
    raw = get_pubmed_metadata(ids, raise_on_error=True, force_refresh=True)
    metadata = _normalize_pubmed_metadata(raw, strict=True).to_dict("records")
    by_id = {}
    for row in metadata:
        dates = (row.get("pubdate") or None, row.get("epubdate") or None)
        for key in (row.get("pmid"), row.get("pmcid")):
            if key:
                # Ambiguous aliases must not silently update a different article.
                if key in by_id and by_id[key] != dates:
                    raise ValueError(f"Conflicting publication dates returned for {key}")
                by_id[key] = dates
    missing = set(ids) - by_id.keys()
    if missing:
        raise ValueError(
            f"PubMed refresh did not return dates for requested IDs: {sorted(missing)}"
        )
    return {key: by_id[key] for key in ids}


def backfill_pubdate_search(
    conn: DbConnection,
    batch_size: int = 1000,
    recompute: bool = False,
    refetch: bool = False,
    start_id: int = 0,
) -> int:
    """Populate search dates in ID order, committing each batch; return updates.

    Use a dedicated connection: commits include pending work on it. Recompute
    revisits populated dates; refetch also reloads both raw dates from PubMed.
    Raw dates and last_updated_at are preserved unless refetch is requested.
    Resume an interrupted run using the last logged ID as start_id.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    if start_id < 0:
        raise ValueError("start_id must be nonnegative")
    last_id = start_id
    updated = 0
    parsed_dates = {}
    missing_only = "" if recompute or refetch else " AND pubdate_search IS NULL"
    while True:
        # Keyset pagination also advances past dates that cannot be normalized.
        rows = conn.execute(
            f"""SELECT * FROM {TABLE_NAME}
WHERE id > %s{missing_only} ORDER BY id LIMIT %s""",
            (last_id, batch_size),
        ).fetchall()
        if not rows:
            return updated
        recovered = recover_publication_ids(conn, rows) if refetch else rows
        fresh = refetch_publication_dates(recovered) if refetch else {}
        changes = []
        for row, identified in zip(rows, recovered, strict=True):
            old_dates = (row.get("pubdate"), row.get("epubdate"))
            dates = fresh[publication_id(identified)] if refetch else old_dates
            # Date strings repeat frequently: parse and warn once per pair.
            if dates not in parsed_dates:
                parsed_dates[dates] = normalize_publication_dates(*dates)
            normalized = parsed_dates[dates]
            previous = row.get("pubdate_search")
            if (
                dates != old_dates
                or normalized != previous
                or identified.get("pmid") != row.get("pmid")
            ):
                changes.append(
                    (
                        identified.get("pmid"),
                        *dates,
                        normalized,
                        row["id"],
                        row.get("pmid"),
                        row.get("pmcid"),
                        row.get("doi"),
                        *old_dates,
                        previous,
                    )
                )
        if changes:
            refreshed_at = ", last_updated_at = CURRENT_TIMESTAMP" if refetch else ""
            with conn.cursor() as cursor:
                # Preserve any concurrent change to either raw date or search date.
                cursor.executemany(
                    f"""UPDATE {TABLE_NAME}
SET pmid = %s, pubdate = %s, epubdate = %s, pubdate_search = %s{refreshed_at}
WHERE id = %s AND pmid IS NOT DISTINCT FROM %s
AND pmcid IS NOT DISTINCT FROM %s AND doi IS NOT DISTINCT FROM %s
AND pubdate IS NOT DISTINCT FROM %s
AND epubdate IS NOT DISTINCT FROM %s
AND pubdate_search IS NOT DISTINCT FROM %s""",
                    changes,
                )
                updated += cursor.rowcount
        conn.commit()
        last_id = rows[-1]["id"]
        logging.info("Backfilled %s dates; scanned through metadata ID %s", updated, last_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--recompute", action="store_true", help="Recompute populated dates too")
    parser.add_argument(
        "--refetch", action="store_true", help="Refetch both raw dates for all selected rows"
    )
    parser.add_argument("--start-id", type=int, default=0, help="Resume after this metadata row ID")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.start_id < 0:
        parser.error("--start-id must be nonnegative")
    logging.basicConfig(level=logging.INFO)
    conn = connect()
    try:
        create_db_table(conn)
        conn.commit()  # Persist new columns even if there are no rows to backfill.
        backfill_pubdate_search(
            conn,
            args.batch_size,
            recompute=args.recompute,
            refetch=args.refetch,
            start_id=args.start_id,
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
