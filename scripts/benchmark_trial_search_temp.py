#!/usr/bin/env python3
"""Benchmark trial-condition search using a PostgreSQL temporary candidate table.

This is a standalone experiment, not a production-code change. It creates only
session-local temporary objects; it does not sync trials or modify persistent rows.
Requires a regular (not transaction-read-only) PostgreSQL connection to CREATE TEMP.
"""

from __future__ import annotations

import argparse
import ast
import json
import time
from pathlib import Path

from document_tools.db.postgres import connect

DEFAULT_TERMS = Path(__file__).with_name("melanoma_search_terms.txt")
CUTOFF = "2026-09-28"
EXPECTED_MATCHES = 24493


def read_terms(path: Path) -> list[str]:
    data = path.read_text(encoding="utf-8").strip()
    try:
        values = json.loads(data)
    except json.JSONDecodeError:
        values = ast.literal_eval(data)
    if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
        raise ValueError("Condition input must be a JSON or Python list of strings")
    return sorted({x.strip().lower() for x in values if x.strip()})


def describe_plan(node: dict) -> list[str]:
    details = [node["Node Type"]]
    if node.get("Relation Name"):
        details.append(node["Relation Name"])
    if node.get("Index Name"):
        details.append("via " + node["Index Name"])
    if node.get("Join Type"):
        details.append(node["Join Type"])
    result = [" ".join(details) + f" (estimated rows={node.get('Plan Rows')})"]
    for child in node.get("Plans", []):
        result.extend("  " + line for line in describe_plan(child))
    return result


def timed(conn, label: str, sql: str, params: list | None = None, *, fetch: bool = False):
    start = time.perf_counter()
    cur = conn.execute(sql, params)
    rows = cur.fetchall() if fetch else None
    duration = time.perf_counter() - start
    print(f"{label}: {duration:.3f}s" + (f"; rows={len(rows):,}" if fetch else ""), flush=True)
    return duration, rows


def benchmark(
    conn,
    terms: list[str],
    cutoff: str,
    statuses: list[str],
    require_intervention: bool,
    no_nestloop: bool,
) -> dict:
    report = {"cutoff": cutoff, "terms": len(terms), "stages": {}, "plans": {}}
    # This connection belongs to this script alone, so the table is guaranteed
    # to be private and is removed when the connection closes.
    status_sql = (
        " AND UPPER(COALESCE(trial.overall_status, '')) = ANY(%s::text[])" if statuses else ""
    )
    intervention_sql = (
        " AND NULLIF(BTRIM(COALESCE(trial.intervention_type, '')), '') IS NOT NULL"
        if require_intervention
        else ""
    )
    eligible_sql = f"""
        CREATE TEMP TABLE trial_search_candidates ON COMMIT PRESERVE ROWS AS
        SELECT trial.nct_id, trial.trial_version
        FROM trial_document AS trial
        JOIN (
            SELECT nct_id, MAX(trial_version) AS trial_version
            FROM trial_document
            WHERE trial_version <= %s
            GROUP BY nct_id
        ) latest USING (nct_id, trial_version)
        WHERE TRUE {status_sql} {intervention_sql}
    """
    eligible_params = [cutoff, *([statuses] if statuses else [])]
    elapsed, _ = timed(conn, "create candidate temp table", eligible_sql, eligible_params)
    report["stages"]["create_candidates"] = elapsed
    elapsed, _ = timed(
        conn,
        "index candidate keys",
        """
        CREATE UNIQUE INDEX ON trial_search_candidates(nct_id, trial_version)
    """,
    )
    report["stages"]["index_candidates"] = elapsed
    elapsed, _ = timed(conn, "ANALYZE candidates", "ANALYZE trial_search_candidates")
    report["stages"]["analyze_candidates"] = elapsed
    candidate_count = conn.execute("SELECT COUNT(*) AS n FROM trial_search_candidates").fetchone()[
        "n"
    ]
    report["candidate_count"] = candidate_count
    print(f"Eligible versions: {candidate_count:,}")

    if no_nestloop:
        conn.execute("SET enable_nestloop = off")
        print("Planner setting: enable_nestloop=off")

    start = time.perf_counter()
    rows = conn.execute(
        """SELECT DISTINCT condition_name
        FROM trial_condition_normalization
        WHERE LOWER(term_name) = ANY(%s::text[])""",
        [terms],
    ).fetchall()
    mapped_names = {row["condition_name"].lower() for row in rows}
    report["stages"]["normalized_name_resolution"] = time.perf_counter() - start
    print(
        f"resolved {len(mapped_names):,} normalized source names in "
        f"{report['stages']['normalized_name_resolution']:.3f}s",
        flush=True,
    )

    sql = """SELECT DISTINCT term.nct_id, term.trial_version
        FROM trial_condition AS term
        JOIN trial_search_candidates AS eligible USING (nct_id, trial_version)
        WHERE LOWER(term.name) = ANY(%s::text[])"""
    matched_names = sorted(set(terms) | mapped_names)
    plan_row = conn.execute("EXPLAIN (FORMAT JSON) " + sql, [matched_names]).fetchone()
    plan = plan_row["QUERY PLAN"]
    if isinstance(plan, str):
        plan = json.loads(plan)
    report["plans"]["combined_conditions"] = plan[0]["Plan"]
    print("combined_conditions plan:")
    for line in describe_plan(plan[0]["Plan"]):
        print("  " + line)
    elapsed, rows = timed(conn, "combined_conditions", sql, [matched_names], fetch=True)
    report["stages"]["combined_conditions"] = elapsed
    all_keys = {(row["nct_id"], str(row["trial_version"])) for row in rows}
    report["match_count"] = len(all_keys)
    print(f"Union: {len(all_keys):,} trial versions (historical reference: {EXPECTED_MATCHES:,})")
    if (
        not statuses
        and not require_intervention
        and cutoff == CUTOFF
        and len(terms) == 886
        and len(all_keys) != EXPECTED_MATCHES
    ):
        print(
            "WARNING: result count differs from baseline; inspect before changing production code"
        )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conditions-file", type=Path, default=DEFAULT_TERMS)
    parser.add_argument("--cutoff", default=CUTOFF)
    parser.add_argument("--status", action="append", default=[])
    parser.add_argument("--require-intervention", action="store_true")
    parser.add_argument(
        "--no-nestloop",
        action="store_true",
        help="Benchmark alternate hash/merge joins if default plan is poor",
    )
    parser.add_argument("--output", type=Path, default=Path("trial_temp_search_benchmark.json"))
    args = parser.parse_args()
    terms = read_terms(args.conditions_file)
    print(f"Read {len(terms):,} unique terms; cutoff={args.cutoff}; sync disabled", flush=True)
    print("Creating session-local TEMP table only; no persistent DB updates.", flush=True)
    start = time.perf_counter()
    # Import from db.postgres, not clients.clinical_trials.connect: the latter
    # also runs schema setup on writable connections, which is unnecessary here.
    with connect(read_only=False) as conn:
        report = benchmark(
            conn,
            terms,
            args.cutoff,
            [x.strip().upper() for x in args.status],
            args.require_intervention,
            args.no_nestloop,
        )
    report["total_seconds"] = round(time.perf_counter() - start, 3)
    args.output.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"TOTAL: {report['total_seconds']:.3f}s; report: {args.output}")


if __name__ == "__main__":
    main()
