"""Import, export, and generate shared clinical-trial condition ontology mappings."""

import csv
import math
from collections.abc import Iterable
from pathlib import Path

FIELDS = ("name", "ontology", "term_id", "term_name", "score")


def export_conditions(conn, path: Path) -> int:
    """Export unique raw condition names for normalization."""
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


def _replace_mappings(
    conn,
    records: Iterable[tuple[str, str | None, str | None, str | None, float | None]],
    mapper_version: str | None = None,
) -> dict[str, int]:
    """Atomically replace mappings for the condition names supplied in records."""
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
                for record in records:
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
        conn.execute("""DELETE FROM trial_condition_normalization_attempt a
            USING _new_trial_condition_mappings m
            WHERE a.condition_name = m.name""")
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
        no_matches = conn.execute(
            """WITH inserted AS (
            INSERT INTO trial_condition_normalization_attempt (
                condition_name, status, mapper_version
            )
            SELECT DISTINCT name, 'no_match', %s
            FROM _new_trial_condition_mappings m
            WHERE ontology IS NULL AND term_id IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM _new_trial_condition_mappings mapped
                  WHERE mapped.name = m.name
                    AND mapped.ontology IS NOT NULL
                    AND mapped.term_id IS NOT NULL
              )
            RETURNING 1
        ) SELECT COUNT(*) AS total FROM inserted""",
            (mapper_version,),
        ).fetchone()["total"]
    return {"input_rows": count, "mappings": inserted, "no_matches": no_matches}


def import_mappings(conn, path: Path, mapper_version: str | None = None) -> dict[str, int]:
    """Import mappings from CSV, replacing mappings only for supplied raw names.

    An unmapped row clears existing mappings for that name. Conditions not in
    the CSV retain their current normalized rows. The source condition table
    remains unchanged.
    """
    return _replace_mappings(conn, parse_mappings(path), mapper_version=mapper_version)


def trial_term_mapper_available() -> bool:
    """Return whether the optional trial-term normalization dependencies are installed."""
    try:
        import pyarrow  # noqa: F401
        import torch  # noqa: F401
        import transformers  # noqa: F401

        from trial_term_mapper import SapBERTMapper  # noqa: F401
    except ImportError:
        return False
    return True


def disease_index_exists(base_dir: str | Path | None = None) -> bool:
    """Return whether the disease vector index and metadata have been built."""
    try:
        from trial_term_mapper import index_paths
    except ImportError:
        return False
    index_path, metadata_path = index_paths(base_dir)
    return Path(index_path).is_file() and Path(metadata_path).is_file()


def normalize_conditions(
    conn,
    *,
    base_dir: str | Path | None = None,
    top_k: int = 5,
    min_similarity: float | None = 0.5,
    only_unmapped: bool = True,
    mapper_version: str | None = None,
    mapper=None,
) -> dict[str, int]:
    """Map stored trial conditions with the bundled optional SapBERT mapper.

    By default, only raw condition names with no existing normalized mapping are
    processed. Pass ``only_unmapped=False`` to intentionally remap every stored
    condition name.
    """
    if mapper is None:
        try:
            from trial_term_mapper import SapBERTMapper, __version__
        except ImportError as error:
            raise ImportError(
                "Condition normalization requires the optional 'trial-normalization' dependencies"
            ) from error
        mapper = SapBERTMapper()
        if mapper_version is None:
            mapper_version = f"trial_term_mapper/{__version__}"

    query = "SELECT DISTINCT c.name FROM trial_condition c"
    if only_unmapped:
        query += """
            WHERE NOT EXISTS (
                SELECT 1 FROM trial_condition_normalization n
                WHERE n.condition_name = c.name
            )
            AND NOT EXISTS (
                SELECT 1 FROM trial_condition_normalization_attempt a
                WHERE a.condition_name = c.name
                  AND a.status = 'no_match'
            )"""
    query += " ORDER BY c.name"
    names = [row["name"] for row in conn.execute(query).fetchall()]
    if not names:
        return {"conditions": 0, "input_rows": 0, "mappings": 0, "no_matches": 0}

    mapper.load(base_dir=base_dir)
    records = []
    for name in names:
        matches = mapper.search(name, top_k=top_k, min_similarity=min_similarity)
        if not matches:
            records.append((name, None, None, None, None))
            continue
        records.extend(
            (
                name,
                match["ontology"],
                match["concept_id"],
                match["preferred_name"],
                match["similarity"],
            )
            for match in matches
        )

    stats = _replace_mappings(conn, records, mapper_version=mapper_version)
    return {"conditions": len(names), **stats}


def main() -> None:
    """Command-line interface for trial-condition normalization maintenance."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export", type=Path, metavar="CSV", help="export distinct condition names")
    group.add_argument("--import-csv", type=Path, metavar="CSV", help="load normalized mappings")
    group.add_argument(
        "--normalize",
        action="store_true",
        help="map stored condition names with the bundled disease index",
    )
    group.add_argument(
        "--refresh-index",
        action="store_true",
        help="export current GraphKB disease terms and refresh the local index",
    )
    parser.add_argument(
        "--mapper-version", help="optional version/provenance label stored with imported mappings"
    )
    parser.add_argument(
        "--base-dir",
        help="normalization index directory (defaults to DOCUMENT_TOOLS_CACHE_DIR/trial_term_mapper)",
    )
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--min-similarity", type=float, default=0.5)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--url", help="GraphKB API URL (default: GRAPHKB_URL or staging API)")
    parser.add_argument("--username", help="GraphKB username (default: GRAPHKB_USER)")
    parser.add_argument("--password", help="GraphKB password (default: GRAPHKB_PASS)")
    parser.add_argument(
        "--all",
        action="store_true",
        help="with --normalize, remap all condition names instead of only unmapped names",
    )
    args = parser.parse_args()

    if args.refresh_index:
        from trial_term_mapper.gkb import refresh

        refresh(
            base_dir=args.base_dir,
            url=args.url,
            username=args.username,
            password=args.password,
            batch_size=args.batch_size,
            rebuild=args.rebuild,
        )
        return

    from document_tools.clients.clinical_trials import connect

    with connect(read_only=bool(args.export)) as conn:
        if args.export:
            print(
                f"exported {export_conditions(conn, args.export)} unique conditions to {args.export}"
            )
            return
        if args.import_csv:
            stats = import_mappings(conn, args.import_csv, mapper_version=args.mapper_version)
            print(
                f"processed {stats['input_rows']} mapping rows; stored "
                f"{stats['mappings']} condition mappings"
            )
            return
        stats = normalize_conditions(
            conn,
            base_dir=args.base_dir,
            top_k=args.top_k,
            min_similarity=args.min_similarity,
            only_unmapped=not args.all,
            mapper_version=args.mapper_version,
        )
        print(
            f"normalized {stats['conditions']} condition names from {stats['input_rows']} "
            f"mapping rows; stored {stats['mappings']} condition mappings"
        )


if __name__ == "__main__":
    main()
