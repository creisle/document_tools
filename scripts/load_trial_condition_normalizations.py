"""Export distinct condition names and map them to ontology terms once per name.

The mapping CSV fields are: name,ontology,term_id,term_name,score.
`name` identifies the raw condition; reported/derived and MeSH identity are
intentionally not part of the normalized table. All trial versions containing
the same original name can use the same mapping.
"""

import argparse
import csv
import math
from pathlib import Path

FIELDS = ("name", "ontology", "term_id", "term_name", "score")


def export_conditions(conn, path: Path) -> int:
    """Export unique raw condition names for normalization outside this package."""
    count = 0
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT name FROM trial_condition ORDER BY name")
            while rows := cur.fetchmany(10000):
                for row in rows:
                    writer.writerow({"name": row["name"]})
                    count += 1
    return count


def parse_mappings(path: Path):
    """Validate and yield one mapping per raw name, ontology, and term."""
    seen = set()
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not set(FIELDS).issubset(reader.fieldnames):
            raise ValueError(f"mapping CSV requires columns: {', '.join(FIELDS)}")
        for line_no, row in enumerate(reader, start=2):
            name = row["name"]
            ontology = (row["ontology"] or "").strip()
            term_id = (row["term_id"] or "").strip()
            term_name = row["term_name"] or None
            raw_score = (row["score"] or "").strip()
            if not name or not name.strip():
                raise ValueError(f"line {line_no}: empty raw condition name")
            if bool(ontology) != bool(term_id):
                raise ValueError(
                    f"line {line_no}: ontology and term_id must be both set or both blank"
                )
            if not term_id and (term_name or raw_score):
                raise ValueError(f"line {line_no}: unmapped terms cannot have a label or score")
            score = float(raw_score) if raw_score else None
            if score is not None and not math.isfinite(score):
                raise ValueError(f"line {line_no}: score must be finite")
            identity = (name, ontology, term_id)
            if identity in seen:
                raise ValueError(f"line {line_no}: duplicate mapping identity {identity}")
            seen.add(identity)
            yield (name, ontology or None, term_id or None, term_name, score)


def import_mappings(conn, path: Path, *, mapper_version: str | None = None) -> dict[str, int]:
    """Atomically replace global mappings for supplied original condition names.

    An unmapped row clears existing mappings for that name. Conditions not in
    the CSV retain their current normalized rows. The source condition table
    remains unchanged.
    """
    with conn.transaction():
        conn.execute("""CREATE TEMP TABLE _new_trial_condition_mappings (
            name TEXT NOT NULL,
            ontology TEXT,
            term_id TEXT,
            term_name TEXT,
            score DOUBLE PRECISION
        ) ON COMMIT DROP""")
        count = 0
        with conn.cursor() as cur:
            with cur.copy("""COPY _new_trial_condition_mappings
                (name, ontology, term_id, term_name, score) FROM STDIN""") as copy:
                for record in parse_mappings(path):
                    copy.write_row(record)
                    count += 1
        missing = conn.execute("""SELECT m.name
            FROM _new_trial_condition_mappings m
            WHERE NOT EXISTS (SELECT 1 FROM trial_condition c WHERE c.name = m.name)
            LIMIT 1""").fetchone()
        if missing:
            raise ValueError(f"mapping source condition not found: {missing}")
        conn.execute("""DELETE FROM trial_condition_normalization n
            USING _new_trial_condition_mappings m
            WHERE n.condition_name = m.name""")
        inserted = conn.execute(
            """WITH inserted AS (
            INSERT INTO trial_condition_normalization (
                condition_name, ontology, term_id, term_name, score, mapper_version
            )
            SELECT name, ontology, term_id, term_name, score, %s
            FROM _new_trial_condition_mappings
            WHERE ontology IS NOT NULL AND term_id IS NOT NULL
            RETURNING 1
        ) SELECT COUNT(*) AS total FROM inserted""",
            (mapper_version,),
        ).fetchone()["total"]
    return {"input_rows": count, "mappings": inserted}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export", type=Path, metavar="CSV", help="export distinct condition names")
    group.add_argument("--import-csv", type=Path, metavar="CSV", help="load normalized mappings")
    parser.add_argument(
        "--mapper-version", help="optional version of the normalization package/index"
    )
    args = parser.parse_args()

    from document_tools.clients.clinical_trials import connect

    with connect(read_only=bool(args.export)) as conn:
        if args.export:
            print(
                f"exported {export_conditions(conn, args.export)} unique conditions to {args.export}"
            )
        else:
            stats = import_mappings(conn, args.import_csv, mapper_version=args.mapper_version)
            print(
                f"processed {stats['input_rows']} mapping rows; stored "
                f"{stats['mappings']} condition mappings"
            )


if __name__ == "__main__":
    main()
