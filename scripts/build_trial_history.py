"""Preload historical ClinicalTrials.gov versions into PostgreSQL.

This is an offline/setup utility, not a runtime dependency of document_tools.
It downloads only the Anamnesis tables needed by build_trial_document(),
reconstructs nested ClinicalTrials.gov-style records for every historical
version, renders the Markdown document, and upserts every version into the
normal versioned trial_document table. It seeds the global ClinicalTrials.gov
sync watermark from the newest historical date covered by the imported snapshot.

Install historical-import dependencies with:

    poetry install --with history

Hugging Face access must already be granted for:

    anamnesis-data/clinical_trials_history

Authenticate first with:

    hf auth login
"""

# ruff: noqa: S608
from __future__ import annotations

import argparse
import html
import json
import logging
import multiprocessing as mp
import os
import re
import tempfile
from collections.abc import Iterable
from datetime import date
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import duckdb
import pandas as pd
import tqdm
from huggingface_hub import snapshot_download
from markdownify import markdownify

from document_tools.clients.clinical_trials import (
    TRIAL_TABLE_NAME,
    batch_upsert_trial_documents,
    build_trial_document,
    clear_nonlatest_trial_json,
    connect,
    parse_intervention_types,
    parse_trial_age,
    parse_trial_sex,
    replace_trial_terms,
    set_trial_sync_date,
    upsert_trial_aliases,
)
from document_tools.parsers.trial_terms import extract_trial_conditions, extract_trial_drugs
from document_tools.types import DbConnection

REPO_ID = "anamnesis-data/clinical_trials_history"
DEFAULT_DUCKDB_MEMORY_LIMIT = "128GB"
DEFAULT_DUCKDB_THREADS = 4
DEFAULT_MAX_WORKERS = 4

TABLES = (
    "core",
    "conditions",
    "locations",
    "interventions",
    "arm_groups",
    "intervention_arm_links",
    "id_aliases",
)


def _normalize_historical_value(value: object) -> object:
    """Normalize every string in a reconstructed Anamnesis trial record."""
    if isinstance(value, str):
        value = html.unescape(value)
        if re.search(r"</?[A-Za-z][^>]*>", value):
            return markdownify(value, bullets="*").strip()
        return value
    if isinstance(value, list):
        return [_normalize_historical_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_historical_value(item) for item in value)
    if isinstance(value, dict):
        return {key: _normalize_historical_value(item) for key, item in value.items()}
    return value


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _parquet_glob(root: Path, table: str) -> str:
    return str(root / table / "*.parquet")


def _columns(conn: duckdb.DuckDBPyConnection, parquet_glob: str) -> set[str]:
    rows = conn.execute(
        f"DESCRIBE SELECT * FROM read_parquet({_sql_string(parquet_glob)})"
    ).fetchall()
    return {row[0] for row in rows}


def _pick(columns: set[str], *candidates: str, required: bool = True) -> str | None:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    if required:
        raise RuntimeError(
            f"none of the expected columns were present: {', '.join(candidates)}; "
            f"available columns: {sorted(columns)}"
        )
    return None


def _column_expr(column: str | None, alias: str, cast: str = "VARCHAR") -> str:
    if column is None:
        return f"NULL::{cast} AS {_qident(alias)}"
    return f"{_qident(column)} AS {_qident(alias)}"


def _prepare_source(
    local_dir: Path | None, revision: str | None, tables: tuple[str, ...] = TABLES
) -> Path:
    if local_dir is not None:
        return local_dir.expanduser().resolve()
    allow_patterns = [f"{table}/*.parquet" for table in tables]
    downloaded = snapshot_download(
        repo_id=REPO_ID, repo_type="dataset", revision=revision, allow_patterns=allow_patterns
    )
    return Path(downloaded)


def _delete_rebuilt_history(db_conn: DbConnection, source_max_date: str) -> None:
    """Delete historical versions covered by the replacement snapshot."""
    db_conn.execute(f"DELETE FROM {TRIAL_TABLE_NAME} WHERE trial_version <= %s", [source_max_date])


def _clear_nonlatest_trial_json(db_conn: DbConnection) -> None:
    """Keep JSON only on the newest stored version of every trial."""
    db_conn.execute(
        f"""
        UPDATE {TRIAL_TABLE_NAME} AS trial
        SET json_data = NULL
        WHERE trial.json_data IS NOT NULL
          AND EXISTS (
              SELECT 1
              FROM {TRIAL_TABLE_NAME} AS newer
              WHERE newer.nct_id = trial.nct_id
                AND newer.trial_version > trial.trial_version
          )
        """
    )


def _register_existing_trial_versions(
    duck: duckdb.DuckDBPyConnection, db_conn: DbConnection, batch_size: int = 100000
) -> int:
    """Register existing PostgreSQL trial-version keys in DuckDB for incremental imports."""
    duck.execute("CREATE TEMP TABLE existing_trial_versions (nct_id VARCHAR, trial_version DATE)")
    cursor = db_conn.execute(f"SELECT nct_id, trial_version FROM {TRIAL_TABLE_NAME}")
    total = 0
    while rows := cursor.fetchmany(batch_size):
        batch = pd.DataFrame.from_records(rows)
        duck.register("existing_trial_versions_batch", batch)
        try:
            duck.execute(
                "INSERT INTO existing_trial_versions SELECT UPPER(nct_id), CAST(trial_version AS DATE) FROM existing_trial_versions_batch"
            )
        finally:
            duck.unregister("existing_trial_versions_batch")
        total += len(rows)
    duck.execute(
        "CREATE INDEX idx_existing_trial_versions ON existing_trial_versions(nct_id, trial_version)"
    )
    return total


def _build_query(conn: duckdb.DuckDBPyConnection, root: Path, skip_existing: bool = False) -> str:
    paths = {table: _parquet_glob(root, table) for table in TABLES}
    cols = {table: _columns(conn, path) for table, path in paths.items()}
    core = cols["core"]
    c_nct = _pick(core, "nct_id")
    c_ver = _pick(core, "nct_version")
    c_date = _pick(core, "last_update_post_date")
    c_status = _pick(core, "overall_status")
    c_official = _pick(core, "official_title", required=False)
    c_brief_title = _pick(core, "brief_title")
    c_brief_summary = _pick(core, "brief_summary", required=False)
    c_detail = _pick(core, "detailed_description", required=False)
    c_elig = _pick(core, "eligibility_criteria", required=False)
    c_min_age = _pick(core, "minimum_age", required=False)
    c_max_age = _pick(core, "maximum_age", required=False)
    c_sex = _pick(core, "sex", required=False)
    c_obsolete = _pick(core, "is_obsolete", required=False)
    condition_col = _pick(cols["conditions"], "condition", "condition_name", "name")
    loc = cols["locations"]
    loc_facility = _pick(loc, "facility", "facility_name", "name", required=False)
    loc_city = _pick(loc, "city", required=False)
    loc_state = _pick(loc, "state", "state_province", required=False)
    loc_country = _pick(loc, "country", required=False)
    ix = cols["interventions"]
    ix_name = _pick(ix, "intervention_name", "name")
    ix_type = _pick(ix, "intervention_type", "type", required=False)
    arms = cols["arm_groups"]
    arm_label = _pick(arms, "arm_group_label", "label", "arm_label")
    arm_desc = _pick(arms, "description", "arm_group_description", required=False)
    links = cols["intervention_arm_links"]
    link_ix = _pick(links, "intervention_name", "name")
    link_arm = _pick(links, "arm_group_label", "arm_label", "label")

    def src(table: str) -> str:
        return f"read_parquet({_sql_string(paths[table])})"

    obsolete_filter = ""
    if c_obsolete:
        obsolete_filter = f"AND NOT COALESCE(c.{_qident(c_obsolete)}, FALSE)"
    core_select = ",\n            ".join(
        [
            f"c.{_qident(c_nct)} AS nct_id",
            f"c.{_qident(c_ver)} AS nct_version",
            f"CAST(c.{_qident(c_date)} AS VARCHAR) AS version_date",
            f"c.{_qident(c_status)} AS overall_status",
            _column_expr(c_official, "official_title"),
            _column_expr(c_brief_title, "brief_title"),
            _column_expr(c_brief_summary, "brief_summary"),
            _column_expr(c_detail, "detailed_description"),
            _column_expr(c_elig, "eligibility_criteria"),
            _column_expr(c_min_age, "minimum_age"),
            _column_expr(c_max_age, "maximum_age"),
            _column_expr(c_sex, "sex"),
        ]
    )
    loc_fields = ", ".join(
        [
            f"facility := {_qident(loc_facility)}" if loc_facility else "facility := NULL",
            f"city := {_qident(loc_city)}" if loc_city else "city := NULL",
            f"state := {_qident(loc_state)}" if loc_state else "state := NULL",
            f"country := {_qident(loc_country)}" if loc_country else "country := NULL",
        ]
    )
    ix_type_expr = _qident(ix_type) if ix_type else "NULL"
    arm_desc_expr = _qident(arm_desc) if arm_desc else "NULL"
    return f"""
        WITH
        core_ranked AS (
            SELECT
                {core_select},
                ROW_NUMBER() OVER (
                    PARTITION BY UPPER(c.{_qident(c_nct)}), CAST(c.{_qident(c_date)} AS DATE)
                    ORDER BY TRY_CAST(c.{_qident(c_ver)} AS BIGINT) DESC NULLS LAST,
                             c.{_qident(c_ver)} DESC
                ) AS same_date_rank
            FROM {src("core")} c
            WHERE c.{_qident(c_date)} IS NOT NULL
                {obsolete_filter}
        ),
        core_versions AS (
            SELECT * EXCLUDE (same_date_rank),
                   ROW_NUMBER() OVER (
                       PARTITION BY UPPER(nct_id)
                       ORDER BY CAST(version_date AS DATE) DESC,
                                TRY_CAST(nct_version AS BIGINT) DESC NULLS LAST,
                                nct_version DESC
                   ) = 1 AS is_latest
            FROM core_ranked
            WHERE same_date_rank = 1
        ),
        core_filtered AS (
            SELECT *
            FROM core_versions c
            WHERE {"NOT EXISTS (SELECT 1 FROM existing_trial_versions e WHERE e.nct_id = UPPER(c.nct_id) AND e.trial_version = CAST(c.version_date AS DATE))" if skip_existing else "TRUE"}
        ),
        conditions_agg AS (
            SELECT nct_id, nct_version,
                   list(
                       DISTINCT {_qident(condition_col)}
                       ORDER BY {_qident(condition_col)}
                   ) AS conditions
            FROM {src("conditions")}
            WHERE {_qident(condition_col)} IS NOT NULL
            GROUP BY nct_id, nct_version
        ),
        locations_agg AS (
            SELECT nct_id, nct_version,
                   list(struct_pack({loc_fields})) AS locations
            FROM {src("locations")}
            GROUP BY nct_id, nct_version
        ),
        intervention_links AS (
            SELECT nct_id, nct_version, {_qident(link_ix)} AS intervention_name,
                   list(DISTINCT {_qident(link_arm)} ORDER BY {_qident(link_arm)}) AS arm_labels
            FROM {src("intervention_arm_links")}
            GROUP BY nct_id, nct_version, {_qident(link_ix)}
        ),
        interventions_agg AS (
            SELECT i.nct_id, i.nct_version,
                   list(struct_pack(
                       name := i.{_qident(ix_name)},
                       type := {ix_type_expr},
                       armGroupLabels := COALESCE(l.arm_labels, [])
                   )) AS interventions
            FROM {src("interventions")} i
            LEFT JOIN intervention_links l
              ON i.nct_id = l.nct_id
             AND i.nct_version = l.nct_version
             AND i.{_qident(ix_name)} = l.intervention_name
            GROUP BY i.nct_id, i.nct_version
        ),
        arm_links AS (
            SELECT nct_id, nct_version, {_qident(link_arm)} AS arm_label,
                   list(
                       DISTINCT {_qident(link_ix)}
                       ORDER BY {_qident(link_ix)}
                   ) AS intervention_names
            FROM {src("intervention_arm_links")}
            GROUP BY nct_id, nct_version, {_qident(link_arm)}
        ),
        arms_agg AS (
            SELECT a.nct_id, a.nct_version,
                   list(struct_pack(
                       label := a.{_qident(arm_label)},
                       description := {arm_desc_expr},
                       interventionNames := COALESCE(l.intervention_names, [])
                   )) AS arm_groups
            FROM {src("arm_groups")} a
            LEFT JOIN arm_links l
              ON a.nct_id = l.nct_id
             AND a.nct_version = l.nct_version
             AND a.{_qident(arm_label)} = l.arm_label
            GROUP BY a.nct_id, a.nct_version
        )
        SELECT c.*,
               cond.conditions,
               loc.locations,
               ix.interventions,
               arms.arm_groups,
               COUNT(*) OVER () AS _total_rows
        FROM core_filtered c
        LEFT JOIN conditions_agg cond USING (nct_id, nct_version)
        LEFT JOIN locations_agg loc USING (nct_id, nct_version)
        LEFT JOIN interventions_agg ix USING (nct_id, nct_version)
        LEFT JOIN arms_agg arms USING (nct_id, nct_version)
        ORDER BY c.nct_id, TRY_CAST(c.nct_version AS BIGINT) NULLS FIRST, c.nct_version
    """


def _source_max_date(conn: duckdb.DuckDBPyConnection, root: Path) -> str | None:
    """Return the newest historical date covered by the source snapshot."""
    path = _parquet_glob(root, "core")
    columns = _columns(conn, path)
    date_col = _pick(columns, "last_update_post_date")
    obsolete_col = _pick(columns, "is_obsolete", required=False)
    filters = [f"c.{_qident(date_col)} IS NOT NULL"]
    if obsolete_col:
        filters.append(f"NOT COALESCE(c.{_qident(obsolete_col)}, FALSE)")
    row = conn.execute(
        f"SELECT MAX(CAST(c.{_qident(date_col)} AS DATE)) FROM read_parquet({_sql_string(path)}) c WHERE {' AND '.join(filters)}"
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _load_trial_aliases(conn: duckdb.DuckDBPyConnection, root: Path) -> dict[str, str]:
    path = _parquet_glob(root, "id_aliases")
    columns = _columns(conn, path)
    nct_col = _pick(columns, "nct_id")
    alias_col = _pick(columns, "id_alias", "nct_id_alias", "alias", "nct_alias", required=False)
    if alias_col is None:
        ignored = {"nct_id", "nct_version", "ord", "is_obsolete", "obsolete_by"}
        candidates = sorted(columns - ignored)
        if len(candidates) != 1:
            raise RuntimeError(
                f"unable to identify NCT alias column in id_aliases; available columns: {sorted(columns)}"
            )
        alias_col = candidates[0]
    rows = conn.execute(
        f"SELECT DISTINCT UPPER(a.{_qident(alias_col)}) AS alias_nct_id, UPPER(a.{_qident(nct_col)}) AS canonical_nct_id FROM read_parquet({_sql_string(path)}) a WHERE a.{_qident(alias_col)} IS NOT NULL AND regexp_matches(UPPER(a.{_qident(alias_col)}), '^NCT[0-9]{{8}}$') AND UPPER(a.{_qident(alias_col)}) <> UPPER(a.{_qident(nct_col)})"
    ).fetchall()
    aliases = {alias: canonical for alias, canonical in rows}
    core_path = _parquet_glob(root, "core")
    core_columns = _columns(conn, core_path)
    obsolete_by = _pick(core_columns, "obsolete_by", required=False)
    is_obsolete = _pick(core_columns, "is_obsolete", required=False)
    if obsolete_by and is_obsolete:
        obsolete_rows = conn.execute(
            f"SELECT DISTINCT UPPER(c.nct_id) AS alias_nct_id, UPPER(c.{_qident(obsolete_by)}) AS canonical_nct_id FROM read_parquet({_sql_string(core_path)}) c WHERE COALESCE(c.{_qident(is_obsolete)}, FALSE) AND c.{_qident(obsolete_by)} IS NOT NULL AND regexp_matches(UPPER(c.{_qident(obsolete_by)}), '^NCT[0-9]{{8}}$')"
        ).fetchall()
        aliases.update(
            {alias: canonical for alias, canonical in obsolete_rows if alias != canonical}
        )
    return aliases


def _nested_trial(row: dict) -> dict:
    identification = {"nctId": row["nct_id"], "briefTitle": row.get("brief_title")}
    if row.get("official_title"):
        identification["officialTitle"] = row["official_title"]
    description = {}
    if row.get("brief_summary"):
        description["briefSummary"] = row["brief_summary"]
    if row.get("detailed_description"):
        detailed_description = row["detailed_description"]
        if (
            isinstance(detailed_description, str)
            and not re.search(r"</?[A-Za-z][^>]*>", detailed_description)
            and not detailed_description.endswith("\n")
        ):
            detailed_description += "\n"
        description["detailedDescription"] = detailed_description
    eligibility = {}
    if row.get("eligibility_criteria"):
        eligibility["eligibilityCriteria"] = row["eligibility_criteria"]
    if row.get("minimum_age"):
        eligibility["minimumAge"] = row["minimum_age"]
    if row.get("maximum_age"):
        eligibility["maximumAge"] = row["maximum_age"]
    if row.get("sex"):
        eligibility["sex"] = row["sex"]
    trial = {
        "protocolSection": {
            "identificationModule": identification,
            "statusModule": {"overallStatus": row.get("overall_status")},
            "descriptionModule": description,
            "eligibilityModule": eligibility,
            "contactsLocationsModule": {"locations": row.get("locations") or []},
            "conditionsModule": {"conditions": row.get("conditions") or []},
            "armsInterventionsModule": {
                "interventions": row.get("interventions") or [],
                "armGroups": row.get("arm_groups") or [],
            },
        }
    }
    trial["derivedSection"] = {
        "conditionBrowseModule": {"meshes": row.get("mesh_conditions") or []},
        "interventionBrowseModule": {"meshes": row.get("mesh_interventions") or []},
    }
    normalized = _normalize_historical_value(trial)
    assert isinstance(normalized, dict)
    return normalized


_WORKER_COLUMNS: list[str] = []


def _init_render_worker(columns: list[str]) -> None:
    global _WORKER_COLUMNS
    _WORKER_COLUMNS = columns


def _render_historical_row(values: tuple) -> tuple | None:
    row = dict(zip(_WORKER_COLUMNS, values, strict=True))
    trial = _nested_trial(row)
    text = build_trial_document(trial)
    if text is None:
        return None
    return (
        text,
        str(row["nct_id"]).upper(),
        str(row["version_date"]),
        row.get("overall_status"),
        parse_intervention_types(trial),
        parse_trial_age(trial),
        parse_trial_sex(trial),
        json.dumps(trial) if row.get("is_latest") else None,
        extract_trial_conditions(trial),
        extract_trial_drugs(trial),
    )


def _copy_rebuilt_rows(db_conn: DbConnection, rows: Iterable[tuple | None]) -> int:
    """COPY documents then their terms, preserving each historical version."""
    rendered = [row for row in rows if row is not None]
    with db_conn.cursor() as cur:
        with cur.copy(
            f"COPY {TRIAL_TABLE_NAME} (text, nct_id, trial_version, overall_status, intervention_type, age, sex, json_data) FROM STDIN"
        ) as copy:
            for row in rendered:
                copy.write_row(row[:8])
    records = [(row[1], row[2], row[8], row[9]) for row in rendered if len(row) > 8]
    if records:
        # These document versions were just replaced; there are no old terms.
        replace_trial_terms(db_conn, records)
    return len(rendered)


def build_history(
    source_root: Path, batch_size: int, rebuild_existing: bool = False, workers: int | None = None
) -> None:
    """Import all historical ClinicalTrials.gov versions from the source snapshot."""
    duck = duckdb.connect()
    duckdb_memory_limit = os.environ.get("DUCKDB_MEMORY_LIMIT", DEFAULT_DUCKDB_MEMORY_LIMIT)
    duckdb_threads = int(os.environ.get("DUCKDB_THREADS", DEFAULT_DUCKDB_THREADS))
    duckdb_temp_dir = Path(
        os.environ.get(
            "DUCKDB_TEMP_DIRECTORY",
            str(Path(tempfile.gettempdir()) / "document_tools_duckdb_history"),
        )
    )
    duckdb_temp_dir.mkdir(parents=True, exist_ok=True)
    duck.execute(f"SET memory_limit = '{duckdb_memory_limit}'")
    duck.execute(f"SET threads = {max(1, duckdb_threads)}")
    duck.execute("SET preserve_insertion_order = false")
    duck.execute(f"SET temp_directory = '{_sql_string(str(duckdb_temp_dir))[1:-1]}'")
    logging.info(
        "DuckDB memory limit=%s, threads=%s, temp directory=%s",
        duckdb_memory_limit,
        max(1, duckdb_threads),
        duckdb_temp_dir,
    )
    source_max_date = _source_max_date(duck, source_root)
    aliases = _load_trial_aliases(duck, source_root)
    logging.info("loading %s NCT ID aliases", len(aliases))
    db_conn = connect()
    logging.info("migrating NCT ID aliases in PostgreSQL")
    upsert_trial_aliases(db_conn, aliases)
    logging.info("finished migrating NCT ID aliases")
    skip_existing = not rebuild_existing
    if skip_existing:
        existing_count = _register_existing_trial_versions(duck, db_conn)
        logging.info("skipping %s trial versions already present in PostgreSQL", existing_count)
    else:
        if source_max_date is None:
            raise RuntimeError("historical source contains no dated trial versions")
        logging.info(
            "replacing trial history through %s while preserving newer live versions",
            source_max_date,
        )
        _delete_rebuilt_history(db_conn, source_max_date)
        db_conn.commit()
    query = _build_query(duck, source_root, skip_existing=skip_existing)
    cursor = duck.execute(query)
    columns = [desc[0] for desc in cursor.description]
    progress = None
    worker_count = workers or min(DEFAULT_MAX_WORKERS, max(1, os.cpu_count() or 1))
    pool = (
        ProcessPoolExecutor(
            max_workers=worker_count,
            mp_context=mp.get_context("spawn"),
            initializer=_init_render_worker,
            initargs=(columns,),
        )
        if rebuild_existing
        else None
    )
    if rebuild_existing:
        logging.info("rendering historical documents with %s workers", worker_count)
    try:
        while True:
            raw_rows = cursor.fetchmany(batch_size)
            if not raw_rows:
                break
            if progress is None:
                total_index = columns.index("_total_rows")
                progress = tqdm.tqdm(
                    total=int(raw_rows[0][total_index]),
                    desc="building historical trial versions",
                    unit="version",
                )
            if rebuild_existing:
                assert pool is not None
                rendered = pool.map(_render_historical_row, raw_rows, chunksize=10)
                with db_conn.transaction():
                    copied = _copy_rebuilt_rows(db_conn, rendered)
                logging.debug("copied %s rebuilt trial versions", copied)
            else:
                inserts = []
                for values in raw_rows:
                    row = dict(zip(columns, values, strict=True))
                    trial = _nested_trial(row)
                    text = build_trial_document(trial)
                    if text is None:
                        continue
                    inserts.append(
                        {
                            "nct_id": str(row["nct_id"]).upper(),
                            "trial_version": str(row["version_date"]),
                            "overall_status": row.get("overall_status"),
                            "text": text,
                            "json_data": trial if row.get("is_latest") else None,
                            "intervention_type": parse_intervention_types(trial),
                            "age": parse_trial_age(trial),
                            "sex": parse_trial_sex(trial),
                            "conditions": extract_trial_conditions(trial),
                            "drugs": extract_trial_drugs(trial),
                        }
                    )
                if inserts:
                    insert_df = pd.DataFrame.from_records(inserts)
                    insert_df = insert_df.drop_duplicates(["nct_id", "trial_version"], keep="last")
                    batch_upsert_trial_documents(db_conn, insert_df, no_progress_bar=True)
                    clear_nonlatest_trial_json(db_conn, insert_df["nct_id"].tolist())
            progress.update(len(raw_rows))
        if rebuild_existing:
            logging.info("clearing non-latest trial JSON after replacement import")
            _clear_nonlatest_trial_json(db_conn)
        if source_max_date is not None:
            set_trial_sync_date(db_conn, source_max_date)
            logging.info("set ClinicalTrials.gov sync watermark to %s", source_max_date)
        db_conn.commit()
    finally:
        if pool is not None:
            pool.shutdown()
        if progress is not None:
            progress.close()
        db_conn.close()
        duck.close()


def _build_terms_query(conn: duckdb.DuckDBPyConnection, root: Path) -> str:
    """Join versioned historical reported terms to existing database versions.

    The Hugging Face mesh_conditions and mesh_interventions tables have only
    nct_id, not nct_version. They cannot provide version-specific annotations.
    """
    tables = ("core", "conditions", "interventions")
    paths = {table: _parquet_glob(root, table) for table in tables}
    columns = {table: _columns(conn, path) for table, path in paths.items()}
    core = columns["core"]
    nct = _pick(core, "nct_id")
    version = _pick(core, "nct_version")
    posted = _pick(core, "last_update_post_date")
    obsolete = _pick(core, "is_obsolete", required=False)
    condition = _pick(columns["conditions"], "condition", "condition_name", "name")
    intervention = _pick(columns["interventions"], "intervention_name", "name")
    intervention_type = _pick(columns["interventions"], "intervention_type", "type")
    obsolete_filter = f"AND NOT COALESCE(c.{_qident(obsolete)}, FALSE)" if obsolete else ""
    return f"""
        WITH versions AS (
            SELECT UPPER(c.{_qident(nct)}) AS nct_id,
                   c.{_qident(version)} AS nct_version,
                   CAST(c.{_qident(posted)} AS DATE) AS trial_version,
                   ROW_NUMBER() OVER (
                       PARTITION BY UPPER(c.{_qident(nct)}), CAST(c.{_qident(posted)} AS DATE)
                       ORDER BY TRY_CAST(c.{_qident(version)} AS BIGINT) DESC NULLS LAST,
                                c.{_qident(version)} DESC
                   ) AS same_date_rank
            FROM read_parquet({_sql_string(paths["core"])}) c
            WHERE c.{_qident(posted)} IS NOT NULL {obsolete_filter}
        ),
        selected AS (
            SELECT v.nct_id, v.nct_version, v.trial_version
            FROM versions v
            JOIN existing_trial_versions e
              ON e.nct_id = v.nct_id AND e.trial_version = v.trial_version
            WHERE v.same_date_rank = 1
        ),
        cond AS (
            SELECT UPPER(nct_id) AS nct_id, nct_version,
                   list(DISTINCT {_qident(condition)} ORDER BY {_qident(condition)}) AS terms
            FROM read_parquet({_sql_string(paths["conditions"])})
            WHERE {_qident(condition)} IS NOT NULL
            GROUP BY 1, 2
        ),
        drugs AS (
            SELECT UPPER(nct_id) AS nct_id, nct_version,
                   list(DISTINCT {_qident(intervention)} ORDER BY {_qident(intervention)}) AS terms
            FROM read_parquet({_sql_string(paths["interventions"])})
            WHERE UPPER({_qident(intervention_type)}) = 'DRUG'
              AND {_qident(intervention)} IS NOT NULL
            GROUP BY 1, 2
        )
        SELECT v.nct_id, CAST(v.trial_version AS VARCHAR) AS trial_version,
               cond.terms AS conditions, drugs.terms AS drugs
        FROM selected v
        LEFT JOIN cond ON cond.nct_id = v.nct_id AND cond.nct_version = v.nct_version
        LEFT JOIN drugs ON drugs.nct_id = v.nct_id AND drugs.nct_version = v.nct_version
        ORDER BY v.nct_id, v.trial_version
    """


def backfill_history_terms(source_root: Path, batch_size: int = 500) -> int:
    """Restore exact historical reported terms without changing derived API terms."""
    duck = duckdb.connect()
    db_conn = connect()
    total = 0
    try:
        duck.execute(
            f"SET memory_limit = '{os.environ.get('DUCKDB_MEMORY_LIMIT', DEFAULT_DUCKDB_MEMORY_LIMIT)}'"
        )
        duck.execute(
            f"SET threads = {max(1, int(os.environ.get('DUCKDB_THREADS', DEFAULT_DUCKDB_THREADS)))}"
        )
        duck.execute("SET preserve_insertion_order = false")
        _register_existing_trial_versions(duck, db_conn)
        cursor = duck.execute(_build_terms_query(duck, source_root))
        with tqdm.tqdm(desc="backfilling reported trial terms", unit="version") as progress:
            while raw_rows := cursor.fetchmany(batch_size):
                records = []
                for nct_id, version, conditions, drugs in raw_rows:
                    trial = _nested_trial(
                        {
                            "nct_id": nct_id,
                            "conditions": conditions,
                            "interventions": [
                                {"name": name, "type": "DRUG"} for name in (drugs or [])
                            ],
                        }
                    )
                    records.append(
                        (
                            nct_id,
                            version,
                            extract_trial_conditions(trial),
                            extract_trial_drugs(trial),
                        )
                    )
                with db_conn.transaction():
                    replace_trial_terms(db_conn, records, source="reported")
                total += len(records)
                progress.update(len(records))
        return total
    finally:
        db_conn.close()
        duck.close()


def backfill_json_terms(batch_size: int = 500) -> int:
    """Recover both term sources for stored full API JSON, without network calls."""
    db_conn = connect()
    total = 0
    last_id = 0
    try:
        with tqdm.tqdm(desc="backfilling JSON trial terms", unit="version") as progress:
            while True:
                rows = db_conn.execute(
                    f"SELECT id, nct_id, trial_version, json_data FROM {TRIAL_TABLE_NAME} "
                    "WHERE id > %s AND json_data IS NOT NULL ORDER BY id LIMIT %s",
                    [last_id, batch_size],
                ).fetchall()
                if not rows:
                    break
                records = []
                for row in rows:
                    trial = row["json_data"]
                    if isinstance(trial, str):
                        trial = json.loads(trial)
                    records.append(
                        (
                            row["nct_id"],
                            str(row["trial_version"]),
                            extract_trial_conditions(trial),
                            extract_trial_drugs(trial),
                        )
                    )
                with db_conn.transaction():
                    replace_trial_terms(db_conn, records)
                total += len(records)
                progress.update(len(records))
                last_id = rows[-1]["id"]
        return total
    finally:
        db_conn.close()


# JSON for an intermediate post-snapshot version may have been discarded.
# Choose one stored donor version for both conditions and drugs, and persist
# that association transactionally in trial_term_fallback.


def _nearest_term_copy_query() -> str:
    """Copy terms only to entirely unannotated post-snapshot, non-latest versions.

    Choose the closest stored version by date without inspecting term rows;
    earlier wins ties. This preserves legitimately empty neighbors. Excluding
    all historical and partly annotated target versions avoids interpreting
    absent DRUG interventions or derived terms as gaps. Extracted eligibility
    terms are neither blockers nor donor terms. Record zero-term
    donors too, so they are not reconsidered on subsequent runs.
    The historical cutoff is a bound parameter supplied by the caller.
    """
    return f"""
        WITH donors AS (
            SELECT target.nct_id, target.trial_version,
                   (SELECT neighbor.trial_version
                    FROM {TRIAL_TABLE_NAME} AS neighbor
                    WHERE neighbor.nct_id = target.nct_id
                      AND neighbor.trial_version <> target.trial_version
                    ORDER BY ABS(neighbor.trial_version - target.trial_version),
                             neighbor.trial_version ASC
                    LIMIT 1) AS linked_from_version
            FROM {TRIAL_TABLE_NAME} AS target
            WHERE target.json_data IS NULL
              AND target.trial_version > %s
              AND EXISTS (
                  SELECT 1 FROM {TRIAL_TABLE_NAME} AS later
                  WHERE later.nct_id = target.nct_id
                    AND later.trial_version > target.trial_version
              )
              AND NOT EXISTS (
                  SELECT 1 FROM trial_condition AS exact_conditions
                  WHERE exact_conditions.nct_id = target.nct_id
                    AND exact_conditions.trial_version = target.trial_version
                    AND exact_conditions.source IN ('reported', 'derived')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM trial_drug AS exact_drugs
                  WHERE exact_drugs.nct_id = target.nct_id
                    AND exact_drugs.trial_version = target.trial_version
              )
              AND NOT EXISTS (
                  SELECT 1 FROM trial_term_fallback AS inferred
                  WHERE inferred.nct_id = target.nct_id
                    AND inferred.trial_version = target.trial_version
              )
        ),
        selected AS (
            SELECT * FROM donors WHERE linked_from_version IS NOT NULL
        ),
        copied_conditions AS (
            INSERT INTO trial_condition (nct_id, trial_version, name, source, mesh_id)
            SELECT donor.nct_id, donor.trial_version,
                   terms.name, terms.source, terms.mesh_id
            FROM selected AS donor
            JOIN trial_condition AS terms
              ON terms.nct_id = donor.nct_id
             AND terms.trial_version = donor.linked_from_version
            WHERE terms.source IN ('reported', 'derived')
              AND NOT EXISTS (
                SELECT 1 FROM trial_condition AS exact
                WHERE exact.nct_id = donor.nct_id
                  AND exact.trial_version = donor.trial_version
                  AND exact.source = terms.source
            )
            ON CONFLICT DO NOTHING
            RETURNING nct_id, trial_version, source
        ),
        copied_drugs AS (
            INSERT INTO trial_drug (nct_id, trial_version, name, source, mesh_id)
            SELECT donor.nct_id, donor.trial_version,
                   terms.name, terms.source, terms.mesh_id
            FROM selected AS donor
            JOIN trial_drug AS terms
              ON terms.nct_id = donor.nct_id
             AND terms.trial_version = donor.linked_from_version
            WHERE NOT EXISTS (
                SELECT 1 FROM trial_drug AS exact
                WHERE exact.nct_id = donor.nct_id
                  AND exact.trial_version = donor.trial_version
                  AND exact.source = terms.source
            )
            ON CONFLICT DO NOTHING
            RETURNING nct_id, trial_version, source
        ),
        counts AS (
            SELECT nct_id, trial_version,
                   COUNT(*) FILTER (WHERE source = 'reported') AS reported_conditions,
                   COUNT(*) FILTER (WHERE source = 'derived') AS derived_conditions,
                   0::bigint AS reported_drugs, 0::bigint AS derived_drugs
            FROM copied_conditions GROUP BY nct_id, trial_version
            UNION ALL
            SELECT nct_id, trial_version,
                   0::bigint, 0::bigint,
                   COUNT(*) FILTER (WHERE source = 'reported'),
                   COUNT(*) FILTER (WHERE source = 'derived')
            FROM copied_drugs GROUP BY nct_id, trial_version
        ),
        aggregated AS (
            SELECT donor.nct_id, donor.trial_version, donor.linked_from_version,
                   CASE WHEN donor.linked_from_version < donor.trial_version
                        THEN 'previous' ELSE 'next' END AS direction,
                   COALESCE(SUM(counts.reported_conditions), 0)::integer AS reported_conditions_copied,
                   COALESCE(SUM(counts.derived_conditions), 0)::integer AS derived_conditions_copied,
                   COALESCE(SUM(counts.reported_drugs), 0)::integer AS reported_drugs_copied,
                   COALESCE(SUM(counts.derived_drugs), 0)::integer AS derived_drugs_copied
            FROM selected AS donor
            LEFT JOIN counts USING (nct_id, trial_version)
            GROUP BY donor.nct_id, donor.trial_version, donor.linked_from_version
        ), recorded AS (
            INSERT INTO trial_term_fallback (
                nct_id, trial_version, linked_from_nct_id, linked_from_version,
                direction, reported_conditions_copied, derived_conditions_copied,
                reported_drugs_copied, derived_drugs_copied, terms_copied
            )
            SELECT nct_id, trial_version, nct_id, linked_from_version,
                   direction, reported_conditions_copied, derived_conditions_copied,
                   reported_drugs_copied, derived_drugs_copied,
                   reported_conditions_copied + derived_conditions_copied
                   + reported_drugs_copied + derived_drugs_copied
            FROM aggregated
            WHERE TRUE  -- Disambiguate INSERT ... SELECT ... ON CONFLICT in PostgreSQL.
            ON CONFLICT (nct_id, trial_version) DO UPDATE SET
                linked_from_nct_id = EXCLUDED.linked_from_nct_id,
                linked_from_version = EXCLUDED.linked_from_version,
                direction = EXCLUDED.direction,
                reported_conditions_copied = EXCLUDED.reported_conditions_copied,
                derived_conditions_copied = EXCLUDED.derived_conditions_copied,
                reported_drugs_copied = EXCLUDED.reported_drugs_copied,
                derived_drugs_copied = EXCLUDED.derived_drugs_copied,
                terms_copied = EXCLUDED.terms_copied,
                created_at = CURRENT_TIMESTAMP
            RETURNING terms_copied
        )
        SELECT COUNT(*) AS versions_backfilled,
               COALESCE(SUM(terms_copied), 0) AS terms_copied
        FROM recorded
    """


def backfill_nearest_terms(history_cutoff: str) -> dict[str, int]:
    """Borrow and record terms for post-snapshot non-latest versions only.

    One donor per target version. The copied terms and provenance row are
    inserted together in one database transaction, without exporting a CSV.
    """
    history_cutoff = date.fromisoformat(history_cutoff).isoformat()
    db_conn = connect()
    try:
        with db_conn.transaction():
            row = db_conn.execute(_nearest_term_copy_query(), [history_cutoff]).fetchone()
        return {
            "versions_backfilled": int(row["versions_backfilled"]),
            "terms_copied": int(row["terms_copied"]),
        }
    finally:
        db_conn.close()


def _get_history_cutoff(root: Path) -> str:
    """Use the actual maximum posted date in the pinned historical dataset."""
    with duckdb.connect() as duck:
        cutoff = _source_max_date(duck, root)
    if cutoff is None:
        raise ValueError("historical snapshot has no posted dates")
    return date.fromisoformat(cutoff).isoformat()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--local-dir",
        type=Path,
        help="Existing clinical_trials_history snapshot; otherwise download from Hugging Face",
    )
    parser.add_argument(
        "--revision", default="ea2b04c", help="Pinned Hugging Face revision (default: ea2b04c)"
    )
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Rendering workers for --rebuild-existing; defaults to at most 4",
    )
    parser.add_argument(
        "--rebuild-existing",
        action="store_true",
        help="Replace historical versions through the snapshot date instead of skipping existing versions",
    )
    parser.add_argument(
        "--backfill-terms",
        action="store_true",
        help="Backfill exact reported conditions and DRUG interventions for historical versions",
    )
    parser.add_argument(
        "--backfill-derived",
        action="store_true",
        help="Unsupported: historical MeSH tables are not versioned; use --backfill-json for exact API annotations",
    )
    parser.add_argument(
        "--backfill-json",
        action="store_true",
        help="Backfill reported and derived terms from retained trial JSON",
    )
    parser.add_argument(
        "--backfill-nearest",
        action="store_true",
        help="Borrow from one version ONLY for entirely unannotated post-snapshot non-latest versions",
    )
    parser.add_argument(
        "--history-cutoff",
        type=str,
        help="Last date (YYYY-MM-DD) in pinned HF history; default: determine from pinned core Parquet",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.backfill_derived:
        parser.error(
            "--backfill-derived is not supported: the pinned history's mesh_conditions "
            "and mesh_interventions tables are keyed only by nct_id (no nct_version). "
            "They cannot be attributed to historical versions. Use --backfill-json "
            "for derived terms from retained version-specific API JSON."
        )
    if args.backfill_terms or args.backfill_json or args.backfill_nearest:
        if args.rebuild_existing:
            parser.error("--rebuild-existing cannot be combined with term backfill flags")
        source_root = None
        if args.backfill_terms:
            source_root = _prepare_source(
                args.local_dir, args.revision, ("core", "conditions", "interventions")
            )
            logging.info(
                "backfilled %s historical versions (reported only)",
                backfill_history_terms(source_root, args.batch_size),
            )
        if args.backfill_json:
            logging.info("backfilled %s versions from JSON", backfill_json_terms(args.batch_size))
        if args.backfill_nearest:
            if args.history_cutoff:
                cutoff = date.fromisoformat(args.history_cutoff).isoformat()
            else:
                if source_root is None:
                    source_root = _prepare_source(args.local_dir, args.revision, ("core",))
                cutoff = _get_history_cutoff(source_root)
            logging.info("nearest-version cutoff (historical snapshot max): %s", cutoff)
            logging.info("nearest-version backfill: %s", backfill_nearest_terms(cutoff))
    else:
        source_root = _prepare_source(args.local_dir, args.revision)
        build_history(source_root, args.batch_size, args.rebuild_existing, args.workers)


if __name__ == "__main__":
    main()
