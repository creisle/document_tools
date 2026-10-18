#!/usr/bin/env python3
"""Incrementally normalize clinical-trial conditions using independent workers.

Each worker receives one disjoint partition of the pending condition names,
loads its own SapBERT mapper, and writes/checkpoints to PostgreSQL itself.
Completed conditions (including no-match results) are skipped on reruns.
No existing normalization rows are truncated.
"""

import argparse
import logging
import math
import multiprocessing
import os
import time
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from importlib.metadata import version

from document_tools.db import connect

TOP_K = 3
PROGRESS_TABLE = "trial_condition_normalization_progress"
LOG = logging.getLogger(__name__)
LOG_FORMAT = "%(asctime)s %(levelname)s [pid %(process)d] %(message)s"


def best_matches(mapper, condition, min_score):
    """Top three distinct ontology concepts meeting the score cutoff."""
    result = mapper.search(condition, top_k=TOP_K)
    if hasattr(result, "to_dict") and not isinstance(result, Mapping):
        result = result.to_dict(orient="records")
    if isinstance(result, Mapping):
        result = result.get("results", [result])
    matches = {}
    for value in result:
        row = value if isinstance(value, Mapping) else vars(value)
        score = row.get("score", row.get("similarity"))
        term_id = row.get("concept_id") or row.get("term_id") or row.get("code")
        ontology = row.get("ontology") or row.get("source")
        if score is None or not term_id or not ontology:
            raise ValueError(f"Unrecognized mapper result for {condition!r}: {row!r}")
        score = float(score)
        if not math.isfinite(score):
            raise ValueError(f"Non-finite similarity for {condition!r}")
        if score < min_score:
            continue
        term_name = row.get("preferred_name") or row.get("term_name") or row.get("name")
        key = (str(ontology), str(term_id))
        candidate = (key[0], key[1], str(term_name) if term_name is not None else None, score)
        if key not in matches or score > matches[key][3]:
            matches[key] = candidate
    return sorted(matches.values(), key=lambda m: (-m[3], m[0], m[1]))[:TOP_K]


def prepare_database(conn):
    LOG.info("Checking normalization progress table and indexes")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {PROGRESS_TABLE} (
            condition_name TEXT PRIMARY KEY,
            mapper_version TEXT NOT NULL,
            min_score DOUBLE PRECISION NOT NULL,
            top_k INTEGER NOT NULL,
            matches_count INTEGER NOT NULL CHECK (matches_count >= 0),
            completed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # The normalization table's existing ontology lookup index does not cover
    # lookups by raw condition name, which are needed to resume efficiently.
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_name
        ON trial_condition_normalization (condition_name, mapper_version)
    """)


def pending_conditions(conn, mapper_version, min_score):
    """Find unprocessed names, including names whose mapping rows were deleted."""
    LOG.info("Finding distinct conditions not yet mapped with the current settings")
    return [
        row["name"]
        for row in conn.execute(
            f"""
        WITH names AS (
            SELECT DISTINCT name FROM trial_condition WHERE name <> ''
        )
        SELECT c.name
        FROM names AS c
        LEFT JOIN {PROGRESS_TABLE} AS p ON p.condition_name = c.name
        WHERE TRUE
          AND (
              p.condition_name IS NULL
              OR p.mapper_version <> %s
              OR p.min_score <> %s
              OR p.top_k <> %s
              OR (p.matches_count > 0 AND NOT EXISTS (
                  SELECT 1 FROM trial_condition_normalization AS n
                  WHERE n.condition_name = c.name AND n.mapper_version = %s
              ))
          )
        ORDER BY c.name
    """,
            (mapper_version, min_score, TOP_K, mapper_version),
        )
    ]


def save_batch(conn, results, mapper_version, min_score):
    """Atomically persist a batch of *distinct* conditions and their checkpoints.

    PostgreSQL expands the normalized terms to all matching trial versions in
    one join. Names without acceptable matches still get progress records.
    """
    if not results:
        return 0
    names = [condition for condition, _ in results]
    if len(names) != len(set(names)):
        raise ValueError("A batch contains repeated condition names")

    matches = [
        (condition, ontology, term_id, term_name, float(score))
        for condition, concepts in results
        for ontology, term_id, term_name, score in concepts
    ]
    with conn.transaction():
        conn.execute(
            "DELETE FROM trial_condition_normalization WHERE condition_name = ANY(%s::text[])",
            (names,),
        )
        inserted = 0
        if matches:
            condition_names, ontologies, ids, labels, scores = map(list, zip(*matches))
            cursor = conn.execute(
                """
                INSERT INTO trial_condition_normalization
                    (nct_id, trial_version, condition_name, ontology, term_id,
                     term_name, score, mapper_version)
                SELECT DISTINCT c.nct_id, c.trial_version, c.name,
                       m.ontology, m.term_id, m.term_name, m.score,
                       %s::text
                FROM UNNEST(
                    %s::text[], %s::text[], %s::text[],
                    %s::text[], %s::double precision[]
                ) AS m(condition_name, ontology, term_id, term_name, score)
                JOIN trial_condition AS c ON c.name = m.condition_name
                ON CONFLICT DO NOTHING
            """,
                (mapper_version, condition_names, ontologies, ids, labels, scores),
            )
            inserted = cursor.rowcount
        conn.execute(
            f"""
            INSERT INTO {PROGRESS_TABLE}
                (condition_name, mapper_version, min_score, top_k, matches_count, completed_at)
            SELECT p.condition_name, %s::text, %s::double precision, %s::integer,
                   p.matches_count, CURRENT_TIMESTAMP
            FROM UNNEST(%s::text[], %s::integer[])
                AS p(condition_name, matches_count)
            ON CONFLICT (condition_name) DO UPDATE SET
                mapper_version = EXCLUDED.mapper_version,
                min_score = EXCLUDED.min_score,
                top_k = EXCLUDED.top_k,
                matches_count = EXCLUDED.matches_count,
                completed_at = EXCLUDED.completed_at
        """,
            (mapper_version, min_score, TOP_K, names, [len(concepts) for _, concepts in results]),
        )
    return inserted


def sync_new_trial_versions(conn, mapper_version, min_score):
    """Reuse existing matches if new trial versions contain known conditions."""
    LOG.info("Linking cached condition mappings to any newly added trial versions")
    with conn.transaction():
        result = conn.execute(
            f"""
            WITH cached AS (
                SELECT DISTINCT ON (n.condition_name, n.ontology, n.term_id)
                    n.condition_name, n.ontology, n.term_id,
                    n.term_name, n.score, n.mapper_version
                FROM trial_condition_normalization AS n
                JOIN {PROGRESS_TABLE} AS p ON p.condition_name = n.condition_name
                WHERE p.mapper_version = %s AND p.min_score = %s
                  AND p.top_k = %s AND n.mapper_version = %s
                ORDER BY n.condition_name, n.ontology, n.term_id, n.score DESC
            )
            INSERT INTO trial_condition_normalization
                (nct_id, trial_version, condition_name, ontology, term_id,
                 term_name, score, mapper_version)
            SELECT DISTINCT c.nct_id, c.trial_version, c.name,
                   m.ontology, m.term_id, m.term_name, m.score, m.mapper_version
            FROM cached m
            JOIN trial_condition c ON c.name = m.condition_name
            ON CONFLICT DO NOTHING
        """,
            (mapper_version, min_score, TOP_K, mapper_version),
        )
        return result.rowcount


def partition_conditions(pending, workers):
    """Split names into at most `workers` disjoint partitions, once."""
    count = min(workers, len(pending))
    return [pending[i::count] for i in range(count)] if count else []


def _load_mapper():
    """Initialize inference libraries *inside* the worker process."""
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[name] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    try:
        import torch

        torch.set_num_threads(1)
    except ImportError:
        pass
    try:
        import faiss

        faiss.omp_set_num_threads(1)
    except ImportError:
        pass
    from trial_term_mapper import SapBERTMapper

    started = time.monotonic()
    mapper = SapBERTMapper()
    LOG.info("Loading SapBERT disease model and index")
    mapper.load("disease")
    LOG.info("Mapper loaded in %.1fs", time.monotonic() - started)
    return mapper


def process_partition(
    worker_id, pending, mapper_version, min_score, progress_every, commit_every, verbose=False
):
    """Run an entire partition locally: mapper, database and checkpointing.

    No condition-level IPC, no shared mapper, and no shared DB connection.
    The parent passes one list of names to each worker and receives one summary.
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO, format=LOG_FORMAT, force=True
    )
    LOG.info("Worker %d: starting %d conditions", worker_id, len(pending))
    mapper = _load_mapper()
    started = time.monotonic()
    matched = unmatched = inserted_total = 0
    buffer = []

    # Open independently *after* spawning, never pass a connection from parent.
    with connect() as conn:
        LOG.info("Worker %d: connected to PostgreSQL", worker_id)
        for idx, condition in enumerate(pending, 1):
            try:
                matches = best_matches(mapper, condition, min_score)
            except Exception:
                LOG.exception("Worker %d: failed to map %r", worker_id, condition)
                raise
            buffer.append((condition, matches))
            matched += bool(matches)
            unmatched += not bool(matches)
            if verbose:
                LOG.debug("Worker %d: %r -> %d matches", worker_id, condition, len(matches))

            if len(buffer) >= commit_every or idx == len(pending):
                try:
                    inserted_total += save_batch(conn, buffer, mapper_version, min_score)
                except Exception:
                    LOG.exception(
                        "Worker %d: failed to save %d conditions; previous batches remain committed",
                        worker_id,
                        len(buffer),
                    )
                    raise
                LOG.debug("Worker %d: committed batch of %d conditions", worker_id, len(buffer))
                buffer.clear()

            if idx % progress_every == 0 or idx == len(pending):
                elapsed = max(time.monotonic() - started, 1e-6)
                rate = idx / elapsed
                LOG.info(
                    "Worker %d: %d/%d (%.1f%%), %.2f conditions/s, ETA %.1f min, "
                    "matched=%d unmatched=%d inserted_rows=%d",
                    worker_id,
                    idx,
                    len(pending),
                    idx * 100 / len(pending),
                    rate,
                    (len(pending) - idx) / rate / 60,
                    matched,
                    unmatched,
                    inserted_total,
                )
    return {
        "worker": worker_id,
        "processed": len(pending),
        "matched": matched,
        "unmatched": unmatched,
        "inserted": inserted_total,
    }


def run(min_score, progress_every, workers=1, commit_every=50, verbose=False):
    mapper_version = version("trial-term-mapper")
    LOG.info(
        "Starting normalization: mapper=%s min_score=%.3f top_k=%d workers=%d",
        mapper_version,
        min_score,
        TOP_K,
        workers,
    )
    LOG.info("Fetching pending condition names from PostgreSQL once")
    with connect() as conn:
        prepare_database(conn)
        pending = pending_conditions(conn, mapper_version, min_score)
    LOG.info("%d conditions need mapping", len(pending))
    parts = partition_conditions(pending, workers)
    del pending

    totals = {"processed": 0, "matched": 0, "unmatched": 0, "inserted": 0}
    if len(parts) == 1:
        # Avoid spawning a new process for the single-worker case.
        result = process_partition(
            1, parts[0], mapper_version, min_score, progress_every, commit_every, verbose
        )
        for field in totals:
            totals[field] += result[field]
    elif parts:
        LOG.info(
            "Starting %d independent workers, one partition per worker: %s",
            len(parts),
            [len(p) for p in parts],
        )
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=len(parts), mp_context=ctx) as pool:
            futures = [
                pool.submit(
                    process_partition,
                    i,
                    part,
                    mapper_version,
                    min_score,
                    progress_every,
                    commit_every,
                    verbose,
                )
                for i, part in enumerate(parts, 1)
            ]
            # No per-condition messages/results are passed between processes.
            for future in as_completed(futures):
                result = future.result()
                LOG.info(
                    "Worker %d finished: %d conditions, %d inserted rows",
                    result["worker"],
                    result["processed"],
                    result["inserted"],
                )
                for field in totals:
                    totals[field] += result[field]
    LOG.info("All workers finished: %s", totals)
    with connect() as conn:
        inserted = sync_new_trial_versions(conn, mapper_version, min_score)
    LOG.info("Finished: linked %d existing mappings to newly added trial versions", inserted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-score", type=float, default=0.80)
    parser.add_argument(
        "--progress-every",
        type=int,
        default=100,
        help="Log progress every N conditions per worker (default: 100)",
    )
    parser.add_argument(
        "--commit-every",
        type=int,
        default=50,
        help="Commit N conditions in one transaction (default: 50)",
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="Number of independent partitions and processes"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Log each condition searched and saved"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format=LOG_FORMAT)
    if not math.isfinite(args.min_score) or not 0 <= args.min_score <= 1:
        parser.error("--min-score must be between 0 and 1")
    if args.progress_every < 1 or args.commit_every < 1 or args.workers < 1:
        parser.error("--progress-every, --commit-every and --workers must be at least 1")
    run(args.min_score, args.progress_every, args.workers, args.commit_every, args.verbose)


if __name__ == "__main__":
    main()
