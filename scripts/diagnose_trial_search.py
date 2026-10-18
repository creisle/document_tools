#!/usr/bin/env python3
"""Profile the actual document_tools search_trials database stages, without syncing.

Uses the current package's private query helpers so the diagnosed SQL matches
production search_trials(). All database access is read-only. Run from the
repository root with Poetry; the provided term file is an ast.literal_eval list.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from document_tools.clients import clinical_trials as ct

DEFAULT_TERMS = Path(__file__).with_name("melanoma_search_terms.txt")
STAGE_NAMES = ("latest_versions", "raw_conditions", "normalized_conditions", "fetch_documents")


def load_terms(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8").strip()
    try:
        values = json.loads(raw)
    except json.JSONDecodeError:
        values = ast.literal_eval(raw)
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("The terms file must contain a JSON or Python list of strings")
    return sorted({value.strip().lower() for value in values if value.strip()})


def normalize_statuses(values: list[str] | None) -> set[str] | None:
    if not values:
        return None
    return {value.strip().upper() for value in values if value.strip()}


def parameter_summary(params) -> list[dict]:
    if params is None:
        return []
    result = []
    for value in params:
        if isinstance(value, (list, tuple)):
            result.append({"type": type(value).__name__, "items": len(value)})
        else:
            result.append({"type": type(value).__name__, "value": str(value)})
    return result


class TracedCursor:
    def __init__(self, cursor, entry: dict):
        self.cursor = cursor
        self.entry = entry

    def fetchall(self):
        start = time.perf_counter()
        rows = self.cursor.fetchall()
        self.entry["fetch_seconds"] = round(time.perf_counter() - start, 3)
        self.entry["returned_rows"] = len(rows)
        return rows

    def fetchone(self):
        start = time.perf_counter()
        row = self.cursor.fetchone()
        self.entry["fetch_seconds"] = round(time.perf_counter() - start, 3)
        self.entry["returned_rows"] = int(row is not None)
        return row

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class TracedConnection:
    """Record the precise SQL and parameters issued by the existing helpers."""

    def __init__(self, connection):
        self.connection = connection
        self.stage = "unknown"
        self.queries: list[dict] = []

    def execute(self, sql, params=None):
        entry = {
            "stage": self.stage,
            "sql": str(sql),
            "parameters": parameter_summary(params),
            "_params": params,
        }
        self.queries.append(entry)
        start = time.perf_counter()
        try:
            cursor = self.connection.execute(sql, params)
        except Exception as exc:
            entry["execute_seconds"] = round(time.perf_counter() - start, 3)
            entry["error"] = f"{type(exc).__name__}: {exc}"
            raise
        entry["execute_seconds"] = round(time.perf_counter() - start, 3)
        return TracedCursor(cursor, entry)


@contextmanager
def timed_stage(traced: TracedConnection, report: dict, stage: str):
    traced.stage = stage
    start = time.perf_counter()
    print(f"Starting {stage}...", flush=True)
    try:
        yield
    finally:
        seconds = round(time.perf_counter() - start, 3)
        report["stages"][stage] = {"seconds": seconds}
        print(f"  {stage}: {seconds:.3f}s", flush=True)


def simplify_plan_node(node: dict, depth: int = 0) -> list[dict]:
    line = {
        "depth": depth,
        "node": node.get("Node Type"),
        "relation": node.get("Relation Name"),
        "index": node.get("Index Name"),
        "join": node.get("Join Type"),
        "plan_rows": node.get("Plan Rows"),
        "actual_rows": node.get("Actual Rows"),
        "actual_time_ms": node.get("Actual Total Time"),
        "shared_read_blocks": node.get("Shared Read Blocks"),
        "temp_written_blocks": node.get("Temp Written Blocks"),
    }
    nodes = [line]
    for child in node.get("Plans", []):
        nodes.extend(simplify_plan_node(child, depth + 1))
    return nodes


def record_explain_plans(conn, traced: TracedConnection, analyze_stages: set[str]):
    print("Collecting PostgreSQL query plans...", flush=True)
    for query in traced.queries:
        stage = query["stage"]
        analyze = "all" in analyze_stages or stage in analyze_stages
        # EXPLAIN ANALYZE executes the SQL again. Plain EXPLAIN does not.
        prefix = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " if analyze else "EXPLAIN (FORMAT JSON) "
        start = time.perf_counter()
        try:
            row = conn.execute(prefix + query["sql"], query["_params"]).fetchone()
            plan = row["QUERY PLAN"]
            if isinstance(plan, str):
                plan = json.loads(plan)
            plan = plan[0]
            query["explain"] = {
                "analyze": analyze,
                "duration_seconds": round(time.perf_counter() - start, 3),
                "planning_time_ms": plan.get("Planning Time"),
                "execution_time_ms": plan.get("Execution Time"),
                "nodes": simplify_plan_node(plan["Plan"]),
                "full_plan": plan,
            }
            print(f"  {stage}: {'ANALYZE' if analyze else 'estimated plan'} captured", flush=True)
        except Exception as exc:
            query["explain_error"] = f"{type(exc).__name__}: {exc}"
            print(f"  {stage}: EXPLAIN failed: {exc}", flush=True)


def relation_statistics(conn) -> list[dict]:
    names = [
        ct.TRIAL_TABLE_NAME,
        ct.TRIAL_CONDITION_TABLE_NAME,
        ct.TRIAL_CONDITION_NORMALIZATION_TABLE_NAME,
    ]
    rows = conn.execute(
        """SELECT c.relname AS table_name, c.reltuples::bigint AS estimated_rows,
                  pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
                  s.n_live_tup AS stats_live_rows, s.last_analyze,
                  s.last_autoanalyze
           FROM pg_class c
           JOIN pg_namespace n ON n.oid = c.relnamespace
           LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
           WHERE n.nspname = ANY(current_schemas(false))
             AND c.relname = ANY(%s::text[])
           ORDER BY c.relname""",
        [names],
    ).fetchall()
    return [dict(row) for row in rows]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms-file", type=Path, default=DEFAULT_TERMS)
    parser.add_argument("--cutoff-date", default="2026-09-28")
    parser.add_argument("--status", action="append", help="Repeat to include multiple statuses")
    parser.add_argument("--require-intervention", action="store_true")
    parser.add_argument(
        "--skip-document-fetch",
        action="store_true",
        help="Stop after term matching; avoid retrieving full trial text",
    )
    parser.add_argument(
        "--analyze-stage",
        action="append",
        choices=[*STAGE_NAMES, "all"],
        default=[],
        help="EXPLAIN ANALYZE the specified query (runs it twice)",
    )
    parser.add_argument("--statement-timeout-ms", type=int, default=180000)
    parser.add_argument("--output", type=Path, default=Path("trial_search_diagnosis.json"))
    args = parser.parse_args()
    date.fromisoformat(args.cutoff_date)
    if args.statement_timeout_ms < 1000:
        parser.error("--statement-timeout-ms must be at least 1000")
    names = load_terms(args.terms_file)
    statuses = normalize_statuses(args.status)
    report = {
        "inputs": {
            "cutoff_date": args.cutoff_date,
            "unique_condition_names": len(names),
            "status": sorted(statuses) if statuses else None,
            "require_intervention": args.require_intervention,
            "skip_document_fetch": args.skip_document_fetch,
            "statement_timeout_ms": args.statement_timeout_ms,
        },
        "stages": {},
        "queries": [],
        "database": {},
    }
    conn = None
    traced = None
    total_start = time.perf_counter()
    try:
        conn = ct.connect(read_only=True)
        conn.execute(
            "SELECT set_config('statement_timeout', %s, false)", [str(args.statement_timeout_ms)]
        )
        report["database"]["sync_watermark"] = ct.get_trial_sync_date(conn)
        report["database"]["server_current_date"] = ct._current_db_date(conn)
        watermark = report["database"]["sync_watermark"]
        required = min(args.cutoff_date, report["database"]["server_current_date"])
        report["database"]["default_search_would_sync"] = (
            watermark is not None and watermark < required
        )
        report["database"]["table_statistics"] = relation_statistics(conn)
        print(
            f"Conditions: {len(names)} unique; cutoff: {args.cutoff_date}; "
            f"sync watermark: {watermark}; default search would sync: "
            f"{report['database']['default_search_would_sync']}"
        )
        print("Read-only diagnosis; no ClinicalTrials.gov calls or database updates.")
        traced = TracedConnection(conn)

        with timed_stage(traced, report, "latest_versions"):
            selected = ct._selected_trial_versions(traced, args.cutoff_date)
        report["stages"]["latest_versions"]["trial_versions"] = len(selected)

        start = time.perf_counter()
        if statuses is not None:
            selected = [
                row for row in selected if (row["overall_status"] or "").upper() in statuses
            ]
        report["stages"]["status_filter"] = {
            "seconds": round(time.perf_counter() - start, 3),
            "trial_versions": len(selected),
        }
        print(f"  after status: {len(selected):,} versions")

        start = time.perf_counter()
        if args.require_intervention:
            selected = [row for row in selected if (row["intervention_type"] or "").strip()]
        report["stages"]["intervention_filter"] = {
            "seconds": round(time.perf_counter() - start, 3),
            "trial_versions": len(selected),
        }
        print(f"  after intervention: {len(selected):,} versions")
        eligible = [(row["nct_id"], row["trial_version"]) for row in selected]
        report["candidate_versions"] = len(eligible)

        with timed_stage(traced, report, "raw_conditions"):
            raw_keys = ct._search_condition_keys(
                traced, ct.TRIAL_CONDITION_TABLE_NAME, "name", names, eligible
            )
        report["stages"]["raw_conditions"]["matching_versions"] = len(raw_keys)
        print(f"  raw matches: {len(raw_keys):,} versions")

        with timed_stage(traced, report, "normalized_conditions"):
            norm_keys = ct._search_condition_keys(
                traced, ct.TRIAL_CONDITION_NORMALIZATION_TABLE_NAME, "term_name", names, eligible
            )
        report["stages"]["normalized_conditions"]["matching_versions"] = len(norm_keys)
        print(f"  normalized matches: {len(norm_keys):,} versions")
        keys = raw_keys | norm_keys
        report["total_matching_versions"] = len(keys)
        report["matched_only_in_normalization"] = len(norm_keys - raw_keys)
        print(f"  union: {len(keys):,} versions; normalized-only: {len(norm_keys - raw_keys):,}")

        if not args.skip_document_fetch:
            with timed_stage(traced, report, "fetch_documents"):
                result = ct._get_trial_rows_by_keys(traced, keys)
            report["stages"]["fetch_documents"]["documents"] = len(result)
            report["stages"]["fetch_documents"]["dataframe_megabytes"] = round(
                result.memory_usage(index=True, deep=True).sum() / 1024**2, 2
            )
            print(
                f"  fetched {len(result):,} documents "
                f"({report['stages']['fetch_documents']['dataframe_megabytes']} MB)"
            )
    except Exception:
        report["error"] = traceback.format_exc()
        print(report["error"], file=sys.stderr)
    finally:
        if conn is not None and traced is not None:
            record_explain_plans(conn, traced, set(args.analyze_stage))
            for item in traced.queries:
                item.pop("_params", None)
            report["queries"] = traced.queries
        if conn is not None:
            conn.close()
        report["total_seconds_including_explain"] = round(time.perf_counter() - total_start, 3)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(f"\nDiagnostic report: {args.output.resolve()}")
        for name, info in report["stages"].items():
            print(f"  {name:24} {info['seconds']:8.3f}s")
        print("Per-query SQL timings (execution vs. fetching rows):")
        for item in report["queries"]:
            print(
                f"  {item['stage']:24} execute={item.get('execute_seconds', 0):8.3f}s "
                f"fetch={item.get('fetch_seconds', 0):8.3f}s "
                f"rows={item.get('returned_rows', 'unknown')}"
            )
        if report["database"].get("default_search_would_sync"):
            print(
                "WARNING: the default search would synchronize first; this run isolates SQL "
                "and does not time network/API updates."
            )
    return int("error" in report)


if __name__ == "__main__":
    sys.exit(main())
