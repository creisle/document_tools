"""Backfill broad eligibility hints from existing versioned Markdown documents.

This scans stored trial_document.text; it never calls ClinicalTrials.gov and
never changes reported/derived conditions or normalization mappings.
"""

from __future__ import annotations

import argparse
import logging

from document_tools.clients.clinical_trials import connect
from document_tools.parsers.trial_terms import (
    extract_eligibility_conditions,
    extract_eligibility_from_markdown,
    extract_reported_condition_hints,
    extract_title_conditions,
)

# PostgreSQL prefilter only: Python still checks the extracted eligibility section.
PREFILTER = (
    r"solid[[:space:]-]+(tumou?rs?|cancers?|neoplasms?|malignanc(y|ies))"
    r"|(other|any)[[:space:]]+histolog(y|ies)"
)
SOLID_CANCER_PREFILTER = r"solid[[:space:]-]+cancers?"
# PostgreSQL prefilters are deliberately permissive; Python verifies every hint.
TITLE_PREFILTER = r"^#[^\n]*solid[[:space:]-]+(tumou?rs?|cancers?|neoplasms?|malignanc(y|ies))"
REPORTED_CONDITION_PREFILTER = (
    r"solid|mutant|mutat|positive|negative|amplif|fusion|rearrang|"
    r"deletion|deleted|deficient|overexpress|MSI[- ]H|TMB[- ]high|HRD[- ]positive|"
    r"[[:alnum:]-]+[+][[:space:]]|"
    r"[[:alnum:]-]+[[:space:]]+(p[.][[:alpha:]][[:digit:]]+[[:alpha:]*]|"
    r"[[:alpha:]][[:digit:]]+[[:alpha:]*])"
)


def matching_conditions(
    rows: list[dict], *, titles_only: bool = False
) -> list[tuple[str, object, str]]:
    """Return unique version-specific hints from eligibility and/or document titles."""
    matches = []
    for row in rows:
        text = row["text"] or ""
        first_line = text.split("\n", 1)[0]
        title = first_line[2:].strip() if first_line.startswith("# ") else None
        hints = extract_title_conditions(title)
        if not titles_only:
            hints.extend(extract_eligibility_conditions(extract_eligibility_from_markdown(text)))
        for name in dict.fromkeys(hint["name"] for hint in hints):
            matches.append((row["nct_id"], row["trial_version"], name))
    return matches


def store_conditions(conn, conditions: list[tuple[str, object, str]]) -> int:
    """Insert only missing extracted rows, keeping original sources untouched."""
    if not conditions:
        return 0
    ids, versions, names = zip(*conditions)
    cursor = conn.execute(
        """INSERT INTO trial_condition (nct_id, trial_version, name, source, mesh_id)
           SELECT nct_id, trial_version, name, 'extracted', NULL
           FROM UNNEST(%s::text[], %s::date[], %s::text[])
                AS matched(nct_id, trial_version, name)
           ON CONFLICT (nct_id, trial_version, source, name) DO NOTHING""",
        [list(ids), list(versions), list(names)],
    )
    return cursor.rowcount


def backfill_reported_conditions(conn, *, nct_id: str | None = None, dry_run: bool = False) -> int:
    """Backfill broad and biomarker-stripped names from reported conditions.

    Read only the versioned reported-condition table; never load trial documents.
    """
    constraint = "AND reported.nct_id = %s" if nct_id else ""
    params = [REPORTED_CONDITION_PREFILTER]
    if nct_id:
        params.append(nct_id.upper())
    names = conn.execute(
        f"""SELECT DISTINCT reported.name FROM trial_condition AS reported
            WHERE reported.source = 'reported'
              AND reported.name ~* %s {constraint}""",
        params,
    ).fetchall()
    mappings = [
        (row["name"], hint["name"])
        for row in names
        for hint in extract_reported_condition_hints(row["name"])
    ]
    if not mappings:
        return 0
    mappings = list(dict.fromkeys(mappings))
    originals, extracted = zip(*mappings)
    lookup_params = [list(originals), list(extracted)]
    restriction = "AND reported.nct_id = %s" if nct_id else ""
    if nct_id:
        lookup_params.append(nct_id.upper())
    query = f"""FROM UNNEST(%s::text[], %s::text[]) AS hint(original, extracted)
        JOIN trial_condition AS reported
          ON reported.name = hint.original AND reported.source = 'reported'
        WHERE 1 = 1 {restriction}
          AND NOT EXISTS (
              SELECT 1 FROM trial_condition AS existing
              WHERE existing.nct_id = reported.nct_id
                AND existing.trial_version = reported.trial_version
                AND existing.source = 'extracted'
                AND existing.name = hint.extracted
          )"""
    if dry_run:
        result = conn.execute(
            f"SELECT COUNT(DISTINCT (reported.nct_id, reported.trial_version, "
            f"hint.extracted)) AS count {query}",
            lookup_params,
        ).fetchone()
        return result["count"]
    cursor = conn.execute(
        f"""INSERT INTO trial_condition (nct_id, trial_version, name, source, mesh_id)
            SELECT DISTINCT reported.nct_id, reported.trial_version,
                            hint.extracted, 'extracted', NULL
            {query}
            ON CONFLICT (nct_id, trial_version, source, name) DO NOTHING""",
        lookup_params,
    )
    return cursor.rowcount


def backfill(
    conn,
    *,
    batch_size: int = 10000,
    nct_id: str | None = None,
    dry_run: bool = False,
    solid_cancer_only: bool = False,
    titles_only: bool = False,
) -> tuple[int, int, int]:
    """Scan each row at most once in bounded primary-key ranges."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    scanned = matched = inserted = 0
    prefilter = (
        TITLE_PREFILTER
        if titles_only
        else SOLID_CANCER_PREFILTER
        if solid_cancer_only
        else PREFILTER
    )
    missing_only = (
        """
        AND NOT EXISTS (
            SELECT 1 FROM trial_condition AS existing
            WHERE existing.nct_id = trial.nct_id
              AND existing.trial_version = trial.trial_version
              AND existing.source = 'extracted'
              AND existing.name = 'Solid Tumor'
        )
    """
        if solid_cancer_only or titles_only
        else ""
    )

    if nct_id:
        batches = [
            conn.execute(
                f"""SELECT trial.nct_id, trial.trial_version, trial.text
                FROM trial_document AS trial
                WHERE trial.nct_id = %s AND trial.text ~* %s {missing_only}
                ORDER BY trial.trial_version""",
                [nct_id.upper(), prefilter],
            ).fetchall()
        ]
    else:
        max_id = (
            conn.execute("SELECT MAX(id) AS max_id FROM trial_document").fetchone()["max_id"] or 0
        )
        batches = (
            conn.execute(
                f"""SELECT trial.nct_id, trial.trial_version, trial.text
                    FROM trial_document AS trial
                    WHERE trial.id > %s AND trial.id <= %s
                      AND trial.text ~* %s {missing_only}
                    ORDER BY trial.id""",
                [first - 1, first + batch_size - 1, prefilter],
            ).fetchall()
            for first in range(1, max_id + 1, batch_size)
        )

    for rows in batches:
        scanned += len(rows)
        conditions = matching_conditions(rows, titles_only=titles_only)
        if solid_cancer_only:
            conditions = [row for row in conditions if row[2] == "Solid Tumor"]
        matched += len(conditions)
        if not dry_run:
            inserted += store_conditions(conn, conditions)
        if rows:
            logging.info("prefiltered=%d eligible=%d inserted=%d", scanned, matched, inserted)
    return scanned, matched, inserted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=10000, metavar="ID_RANGE")
    parser.add_argument("--nct-id", help="Restrict the backfill to one trial for verification")
    parser.add_argument("--dry-run", action="store_true", help="Count without inserting")
    parser.add_argument(
        "--solid-cancer-only",
        action="store_true",
        help="Backfill only missing Solid Tumor rows from newly supported 'solid cancer' wording",
    )
    parser.add_argument(
        "--reported-conditions-only",
        action="store_true",
        help="Backfill hints from reported conditions, without scanning trial documents",
    )
    parser.add_argument(
        "--titles-only",
        action="store_true",
        help="Backfill missing Solid Tumor hints from stored trial titles only",
    )
    args = parser.parse_args()
    if sum((args.reported_conditions_only, args.solid_cancer_only, args.titles_only)) > 1:
        parser.error(
            "Choose only one of --reported-conditions-only, --solid-cancer-only, or --titles-only"
        )
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    conn = connect(read_only=args.dry_run)
    try:
        if args.reported_conditions_only:
            count = backfill_reported_conditions(conn, nct_id=args.nct_id, dry_run=args.dry_run)
            print(
                f"{'Would insert' if args.dry_run else 'Inserted'}: {count:,} extracted condition hints"
            )
            return
        prefiltered, eligible, inserted = backfill(
            conn,
            batch_size=args.batch_size,
            nct_id=args.nct_id,
            dry_run=args.dry_run,
            solid_cancer_only=args.solid_cancer_only,
            titles_only=args.titles_only,
        )
    finally:
        conn.close()
    print(f"Documents with candidate phrases: {prefiltered:,}")
    print(f"Matched extracted condition rows: {eligible:,}")
    if args.dry_run:
        print("Dry run: no changes made")
    else:
        print(f"New extracted condition rows: {inserted:,}")


if __name__ == "__main__":
    main()
