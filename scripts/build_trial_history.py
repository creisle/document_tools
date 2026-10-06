#!/usr/bin/env python3
"""Preload historical ClinicalTrials.gov versions into PostgreSQL.
This is an offline/setup utility, not a runtime dependency of document_tools.
It downloads only the Anamnesis tables needed by build_trial_document(),
reconstructs nested ClinicalTrials.gov-style records for every historical
version, renders the Markdown document, and upserts every version into the
normal versioned trial_document table. It intentionally does not populate
trial_lookup, so the first current-data request still performs a live check.
One-off dependencies:
    pip install duckdb huggingface_hub
Hugging Face access must already be granted for:
    anamnesis-data/clinical_trials_history
Authenticate first with:
    hf auth login
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import duckdb
import pandas as pd
import tqdm
from huggingface_hub import snapshot_download

from document_tools.clients.clinical_trials import (
    batch_upsert_trial_documents,
    build_trial_document,
    clear_nonlatest_trial_json,
    connect,
    get_all_cancer_trial_ids,
    parse_intervention_types,
    parse_trial_age,
    parse_trial_sex,
)
from document_tools.config import CACHE_DATA_DIR

REPO_ID = "anamnesis-data/clinical_trials_history"
TABLES = (
    "core",
    "conditions",
    "locations",
    "interventions",
    "arm_groups",
    "intervention_arm_links",
)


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


def _prepare_source(local_dir: Path | None, revision: str | None) -> Path:
    if local_dir is not None:
        return local_dir.expanduser().resolve()
    allow_patterns = [f"{table}/*.parquet" for table in TABLES]
    downloaded = snapshot_download(
        repo_id=REPO_ID, repo_type="dataset", revision=revision, allow_patterns=allow_patterns
    )
    return Path(downloaded)


def _load_cancer_trial_ids(cache_file: Path, refresh: bool = False) -> list[str]:
    """Return all interventional cancer trial IDs, caching the complete ID universe locally."""
    cache_file = cache_file.expanduser().resolve()
    if cache_file.exists() and not refresh:
        return [
            line.strip().upper() for line in cache_file.read_text().splitlines() if line.strip()
        ]

    trial_ids = sorted({trial_id.upper() for trial_id in get_all_cancer_trial_ids()})
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text("\n".join(trial_ids) + "\n")
    return trial_ids


def _build_query(conn: duckdb.DuckDBPyConnection, root: Path, max_date: str | None) -> str:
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

    max_date_filter = ""
    if max_date:
        max_date_filter = f"AND c.{_qident(c_date)} <= DATE {_sql_string(max_date)}"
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
            INNER JOIN cancer_trial_ids cancer
              ON UPPER(c.{_qident(c_nct)}) = cancer.nct_id
            WHERE c.{_qident(c_date)} IS NOT NULL
                {obsolete_filter}
                {max_date_filter}
        ),
        core_filtered AS (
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


def _nested_trial(row: dict) -> dict:
    identification = {"nctId": row["nct_id"], "briefTitle": row.get("brief_title")}
    if row.get("official_title"):
        identification["officialTitle"] = row["official_title"]
    description = {}
    if row.get("brief_summary"):
        description["briefSummary"] = row["brief_summary"]
    if row.get("detailed_description"):
        description["detailedDescription"] = row["detailed_description"]
    eligibility = {}
    if row.get("eligibility_criteria"):
        eligibility["eligibilityCriteria"] = row["eligibility_criteria"]
    if row.get("minimum_age"):
        eligibility["minimumAge"] = row["minimum_age"]
    if row.get("maximum_age"):
        eligibility["maximumAge"] = row["maximum_age"]
    if row.get("sex"):
        eligibility["sex"] = row["sex"]
    return {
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


def build_history(
    source_root: Path,
    max_date: str | None,
    batch_size: int,
    cancer_trial_ids_cache: Path,
    refresh_cancer_trial_ids: bool = False,
) -> None:
    """Upsert historical versions for all interventional cancer trials."""
    cancer_trial_ids = _load_cancer_trial_ids(
        cancer_trial_ids_cache, refresh=refresh_cancer_trial_ids
    )
    logging.info("loading history for %s interventional cancer trials", len(cancer_trial_ids))

    duck = duckdb.connect()
    duck.register("cancer_trial_ids", pd.DataFrame({"nct_id": cancer_trial_ids}))
    query = _build_query(duck, source_root, max_date)
    cursor = duck.execute(query)
    columns = [desc[0] for desc in cursor.description]
    db_conn = connect()
    progress = None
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
            inserts = []
            for values in raw_rows:
                row = dict(zip(columns, values))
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
                    }
                )
            if inserts:
                insert_df = pd.DataFrame.from_records(inserts)
                insert_df = insert_df.drop_duplicates(["nct_id", "trial_version"], keep="last")
                batch_upsert_trial_documents(db_conn, insert_df, no_progress_bar=True)
                clear_nonlatest_trial_json(db_conn, insert_df["nct_id"].tolist())
            progress.update(len(raw_rows))
    finally:
        if progress is not None:
            progress.close()
        db_conn.close()
        duck.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--local-dir",
        type=Path,
        help="Existing clinical_trials_history snapshot; otherwise download from Hugging Face",
    )
    parser.add_argument("--revision", help="Optional Hugging Face revision/tag/commit")
    parser.add_argument(
        "--max-date", help="Only include versions publicly posted on/before YYYY-MM-DD"
    )
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument(
        "--cancer-trial-ids-cache",
        type=Path,
        default=CACHE_DATA_DIR / "clinical_trials" / "cancer_trial_ids.txt",
        help="Cached list of all interventional cancer NCT IDs",
    )
    parser.add_argument(
        "--refresh-cancer-trial-ids",
        action="store_true",
        help="Refresh the cached cancer trial ID list from ClinicalTrials.gov",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    source_root = _prepare_source(args.local_dir, args.revision)
    build_history(
        source_root,
        args.max_date,
        args.batch_size,
        args.cancer_trial_ids_cache,
        args.refresh_cancer_trial_ids,
    )


if __name__ == "__main__":
    main()
