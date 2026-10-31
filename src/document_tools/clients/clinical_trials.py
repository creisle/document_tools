import logging
import re
import time
from collections.abc import Iterable
from typing import Literal

import pandas as pd
import requests
import tqdm
from psycopg.types.json import Jsonb

from ..cache import setup_cached_session
from ..config import HTTP_CACHE_FILE
from ..db import append_df_to_sql
from ..db import connect as db_connect
from ..parsers.trial_terms import extract_trial_conditions, extract_trial_drugs
from ..types import DbConnection

BASE_URL = "https://clinicaltrials.gov/api/v2"
TRIAL_TABLE_NAME = "trial_document"
TRIAL_BIOMARKER_TABLE_NAME = "trial_biomarker"
TRIAL_CONDITION_TABLE_NAME = "trial_condition"
TRIAL_DRUG_TABLE_NAME = "trial_drug"
TRIAL_CONDITION_NORMALIZATION_TABLE_NAME = "trial_condition_normalization"
TRIAL_CONDITION_NORMALIZATION_ATTEMPT_TABLE_NAME = "trial_condition_normalization_attempt"
TRIAL_LOOKUP_TABLE_NAME = "trial_lookup"
TRIAL_ALIAS_TABLE_NAME = "trial_alias"
TRIAL_SYNC_TABLE_NAME = "trial_sync_state"
TRIAL_SYNC_SOURCE = "clinicaltrials.gov"
# Stable, application-specific PostgreSQL session advisory lock key.
TRIAL_SYNC_LOCK_KEY = 0x43544753594E43
ONE_WEEK = 60 * 60 * 24 * 7
CACHE_FILE = str(HTTP_CACHE_FILE)
DEFAULT_NCT_SESSION = setup_cached_session(
    cache_name=CACHE_FILE,
    urls_expire_after={"https://clinicaltrials.gov/api/v2": ONE_WEEK},
    cache_control=False,
    allowable_codes=(200, 404),
    per_second=10,
)


def build_trial_document(trial: dict) -> str | None:
    """Build the Markdown trial document from nested ClinicalTrials.gov JSON."""
    protocol = trial.get("protocolSection", {})
    identification = protocol.get("identificationModule", {})
    description = protocol.get("descriptionModule", {})
    eligibility = protocol.get("eligibilityModule", {})
    contacts = protocol.get("contactsLocationsModule", {})
    conditions_module = protocol.get("conditionsModule", {})
    arms_module = protocol.get("armsInterventionsModule", {})
    nct_id = identification.get("nctId", "unknown")
    title = identification.get("officialTitle") or identification.get("briefTitle")
    brief_summary = description.get("briefSummary")
    detailed_description = description.get("detailedDescription")
    eligibility_criteria = eligibility.get("eligibilityCriteria")
    if not title:
        logging.warning(f"trial data has no title. skipping document: {nct_id}")
        return None
    if not brief_summary and not detailed_description and not eligibility_criteria:
        logging.warning(
            f"trial data has no brief_summary, detailed_description, or eligibility_criteria. skipping document: {nct_id}"
        )
        return None

    sections = [
        "\n".join([f"# {title}", "", brief_summary or "", detailed_description or ""]),
        "\n".join(["## Eligibility Criteria", "", eligibility_criteria or ""]),
    ]

    locations = []
    for location in contacts.get("locations", []) or []:
        text = ", ".join(
            str(location[key])
            for key in ["facility", "city", "state", "country"]
            if location.get(key) is not None and not pd.isnull(location.get(key))
        )
        if text:
            locations.append(f"* {text}")
    if locations:
        sections.append("\n".join(["## Locations", "", *locations]))

    conditions = conditions_module.get("conditions", []) or []
    if conditions:
        sections.append("\n".join(["## Conditions", "", *[f"* {c}" for c in conditions]]))

    intervention_text = []
    for intervention in arms_module.get("interventions", []) or []:
        name = intervention.get("name")
        if not name:
            continue
        arms = "; ".join(intervention.get("armGroupLabels", []) or [])
        if arms:
            name += f" (arms: {arms})"
        intervention_text.append(f"* {name}")
    if intervention_text:
        sections.append("\n".join(["## Interventions", "", *intervention_text]))

    arms = []
    for arm in arms_module.get("armGroups", []) or []:
        label = arm.get("label")
        if not label:
            continue
        arm_text = f"### {label}"
        if arm.get("description"):
            arm_text += f"\n\n{arm['description']}"
        intervention_names = arm.get("interventionNames", []) or []
        if intervention_names:
            arm_text += "\n\n" + "\n".join(f"* {name}" for name in intervention_names)
        arms.append(arm_text)
    if arms:
        sections.append("## Arms\n\n" + "\n\n".join(arms))

    return "\n\n".join(section.strip() for section in sections if section.strip()) + "\n"


def get_trial(
    nct_id: str, session: requests.Session = DEFAULT_NCT_SESSION, **session_get_kwargs
) -> dict:
    """Fetch data for a particular ClinicalTrials.gov trial."""
    nct_id = nct_id.upper()
    resp = session.get(BASE_URL + "/studies/" + nct_id, **session_get_kwargs)
    try:
        resp.raise_for_status()
    except requests.HTTPError as err:
        raise requests.HTTPError(
            f"failed to retrieve {nct_id}: HTTP {resp.status_code}: {resp.text[:500]}"
        ) from err
    data = resp.json()
    identification = data["protocolSection"]["identificationModule"]
    if identification["nctId"] != nct_id:
        assert nct_id in identification.get("nctIdAliases", [])
        main_id = identification["nctId"]
        identification["nctIdAliases"] = [main_id] + [
            i for i in identification["nctIdAliases"] if i != main_id
        ]
        identification["nctId"] = nct_id
    return data


def get_trials_from_api(
    nct_ids: list[str],
    progress_bar: bool = True,
    force_refresh: bool = False,
    retries: int = 3,
    strict: bool = True,
) -> list[dict]:
    """Fetch ClinicalTrials.gov records for the requested trial IDs."""
    trials = []
    failures = []
    for nct_id in tqdm.tqdm(
        nct_ids, desc="fetching clinical trial data", disable=(not progress_bar)
    ):
        for attempt in range(retries + 1):
            try:
                trial = (
                    get_trial(nct_id, force_refresh=True) if force_refresh else get_trial(nct_id)
                )
                trials.append(trial)
                break
            except Exception as err:
                if attempt < retries:
                    logging.warning(
                        "failed to retrieve trial %s (%s: %s); retrying %d/%d",
                        nct_id,
                        type(err).__name__,
                        err,
                        attempt + 1,
                        retries,
                    )
                    time.sleep(2**attempt)
                    continue
                logging.warning(
                    "failed to retrieve trial %s after %d attempts: %s: %s",
                    nct_id,
                    retries + 1,
                    type(err).__name__,
                    err,
                )
                failures.append(nct_id)
    if strict and failures:
        raise RuntimeError(
            f"failed to retrieve {len(failures)} clinical trials after retries: {failures}"
        )
    assert len(set(nct_ids)) == len(trials) + len(failures)
    missing_ids = set(nct_ids) - {
        t["protocolSection"]["identificationModule"]["nctId"] for t in trials
    }
    missing_ids -= set(failures)
    assert not missing_ids
    return trials


def get_trial_pmids(trial_ids: list[str]) -> pd.DataFrame:
    rows = []
    for trial in get_trials_from_api(trial_ids):
        protocol = trial.get("protocolSection", {})
        nct_id = protocol.get("identificationModule", {}).get("nctId")
        references = protocol.get("referencesModule", {}).get("references", []) or []
        for reference in references:
            pmid = reference.get("pmid")
            if pmid:
                rows.append({"pmid": pmid, "nct_id": nct_id})
    return pd.DataFrame(rows, columns=["pmid", "nct_id"])


def get_open_cancer_trial_ids(session: requests.Session = DEFAULT_NCT_SESSION) -> list[str]:
    """
    Get all interventional cancer-related trials, regardless of recruitment status.
    record format: {'protocolSection': {'identificationModule': {'nctId': 'NCT####'}}}
    """
    result = []
    next_page_token = None
    query_params = {
        "filter.overallStatus": "NOT_YET_RECRUITING,RECRUITING",
        "filter.advanced": "AREA[StudyType]Interventional",
        "query.cond": "cancer",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    while True:
        if next_page_token is not None:
            query_params["pageToken"] = next_page_token
        resp = session.get(BASE_URL + "/studies", params=query_params)
        resp.raise_for_status()
        data = resp.json()
        next_page_token = data.get("nextPageToken")
        result.extend(
            [r["protocolSection"]["identificationModule"]["nctId"] for r in data["studies"]]
        )
        if not next_page_token:
            break
    return result


def get_all_cancer_trial_ids(session: requests.Session = DEFAULT_NCT_SESSION) -> list[str]:
    """Get all interventional cancer trials, regardless of recruitment status."""
    result = []
    next_page_token = None
    query_params = {
        "filter.advanced": "AREA[StudyType]Interventional",
        "query.cond": "cancer",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    while True:
        if next_page_token is not None:
            query_params["pageToken"] = next_page_token
        resp = session.get(BASE_URL + "/studies", params=query_params)
        resp.raise_for_status()
        data = resp.json()
        next_page_token = data.get("nextPageToken")
        result.extend(
            [r["protocolSection"]["identificationModule"]["nctId"] for r in data["studies"]]
        )
        if not next_page_token:
            break
    return result


def get_trials_updated_since(
    updated_after_date: str,
    session: requests.Session = DEFAULT_NCT_SESSION,
    updated_through_date: str | None = None,
) -> list[str]:
    """Discover NCT IDs posted within an inclusive date window, uncached.

    The upper bound is fixed for an incremental sync so pagination does not
    chase changes posted while the sync is running. The inclusive lower bound
    intentionally rechecks the watermark date to avoid same-day omissions.
    """
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated_after_date):
        raise ValueError("updated_after_date must use YYYY-MM-DD")
    if updated_through_date is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated_through_date):
            raise ValueError("updated_through_date must use YYYY-MM-DD")
        if updated_through_date < updated_after_date:
            raise ValueError("updated_through_date cannot precede updated_after_date")
    end = updated_through_date or "MAX"
    results = []
    next_page_token = None
    query_params = {
        "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{updated_after_date},{end}]",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    # requests-cache supports force_refresh. Do not pass it to custom/ordinary
    # requests.Session instances (including recorded test sessions).
    kwargs = {"force_refresh": True} if session is DEFAULT_NCT_SESSION else {}
    while True:
        if next_page_token is not None:
            query_params["pageToken"] = next_page_token
        resp = session.get(BASE_URL + "/studies", params=query_params, **kwargs)
        resp.raise_for_status()
        data = resp.json()
        next_page_token = data.get("nextPageToken")
        results.extend(
            r["protocolSection"]["identificationModule"]["nctId"] for r in data["studies"]
        )
        if not next_page_token:
            break
    return list(dict.fromkeys(results))


def parse_intervention_types(
    data: dict, blacklisted_types=frozenset(["OTHER", "BEHAVIORAL", "DEVICE", "DIAGNOSTIC_TEST"])
):
    """
    returns an empty string if there are no non-blacklisted intervention types
    """
    types = set()
    for intervention in (
        data.get("protocolSection", {}).get("armsInterventionsModule", {}).get("interventions", [])
    ):
        types.add(intervention["type"].upper())
    return " ".join(sorted(types - blacklisted_types))


def _parse_years(input_string) -> int | None:
    if not input_string:
        return None
    input_string = input_string.lower()
    m = re.match(r"^(\d+) years?$", input_string)
    if m:
        return int(m.group(1))
    if re.match(r"(\d+) (week|month|day|minute|second|hour)s?$", input_string):
        return 0
    logging.warning(f"unable to parse years from: {input_string}")
    return None


def parse_trial_age(data: dict, adult_age_cutoff: int = 18) -> Literal["ADULT", "PEDIATRIC"] | None:
    min_years = _parse_years(data["protocolSection"]["eligibilityModule"].get("minimumAge"))
    max_years = _parse_years(data["protocolSection"]["eligibilityModule"].get("maximumAge"))
    if min_years is not None and min_years >= adult_age_cutoff:
        return "ADULT"
    if max_years is not None and max_years <= adult_age_cutoff:
        return "PEDIATRIC"
    return None


def parse_trial_sex(data: dict) -> Literal["FEMALE", "MALE"] | None:
    sex = data["protocolSection"]["eligibilityModule"].get("sex", "").upper()
    if sex in {"FEMALE", "MALE"}:
        return sex
    return None


def get_trial_intervention_type(trial_id: str) -> str | None:
    try:
        # stale data is ok for our purposes here
        data = get_trial(trial_id, only_if_cached=True, max_stale=None)
    except Exception:
        data = get_trial(trial_id)
    return parse_intervention_types(data)


def simplify_trial_locations(trial_text: str, max_locations: int = 5) -> str:
    """Reduce long trial location listings while preserving Canadian locations."""
    m = re.search(
        r"^(?:#{1,6}\s*)?Locations\n\n(^[\\\\*-] [^\n]+\n)+",
        trial_text,
        re.IGNORECASE | re.MULTILINE,
    )
    if not m:
        logging.debug(
            f"failed to find trial location listings from trial text: {trial_text[:100]!r} . . ."
        )
        return trial_text
    prefix = trial_text[: m.start()]
    suffix = trial_text[m.end() :]
    matched_lines = m.group(0).split("\n")
    heading = matched_lines[0]
    locations = matched_lines[2:]
    if len(locations) <= max_locations:
        return trial_text
    simple_locations = set()
    for location in locations:
        if "canada" in location.lower():
            simple_locations.add(location.lstrip("-").lstrip("*").strip())
        else:
            location = location.split(",")[-1]
            simple_locations.add(location.strip())
    simple_locations -= {""}
    new_location_text = [heading, ""]
    for loc in sorted(simple_locations):
        new_location_text.append("* " + loc)
    new_location_text = "\n".join(new_location_text) + "\n"
    return prefix + new_location_text + suffix


########### CACHE DATABASE METHODS


def _get_trial_version(trial: dict) -> str:
    """Return the public posting date for a ClinicalTrials.gov record version."""
    status = trial.get("protocolSection", {}).get("statusModule", {})
    value = status.get("lastUpdatePostDateStruct", {}).get("date") or status.get(
        "lastUpdatePostDate"
    )
    if not value or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
        raise ValueError("trial is missing a valid last update post date")
    return str(value)


def create_db_table(conn: DbConnection):
    """Create/upgrade versioned trial storage and lookup freshness tables."""
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_TABLE_NAME} (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        text TEXT NOT NULL,
        nct_id TEXT NOT NULL,
        trial_version DATE NOT NULL,
        overall_status TEXT,
        intervention_type TEXT,
        age TEXT,
        sex TEXT,
        json_data JSONB,
        last_updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (nct_id, trial_version)
    )""")
    # Upgrade databases created before trial versioning.
    conn.execute(f"ALTER TABLE {TRIAL_TABLE_NAME} ADD COLUMN IF NOT EXISTS trial_version DATE")
    conn.execute(f"ALTER TABLE {TRIAL_TABLE_NAME} ALTER COLUMN json_data DROP NOT NULL")
    conn.execute(
        f"ALTER TABLE {TRIAL_TABLE_NAME} DROP CONSTRAINT IF EXISTS {TRIAL_TABLE_NAME}_nct_id_key"
    )
    conn.execute(f"""
        UPDATE {TRIAL_TABLE_NAME}
        SET trial_version = COALESCE(
            NULLIF(
                json_data #>> '{{protocolSection,statusModule,lastUpdatePostDateStruct,date}}',
                ''
            )::date,
            NULLIF(json_data #>> '{{protocolSection,statusModule,lastUpdatePostDate}}', '')::date
        )
        WHERE trial_version IS NULL
    """)
    conn.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{TRIAL_TABLE_NAME}_nct_version "
        f"ON {TRIAL_TABLE_NAME}(nct_id, trial_version)"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{TRIAL_TABLE_NAME}_nct_version "
        f"ON {TRIAL_TABLE_NAME}(nct_id, trial_version DESC)"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{TRIAL_TABLE_NAME}_overall_status "
        f"ON {TRIAL_TABLE_NAME}(overall_status)"
    )
    for table_name in (TRIAL_CONDITION_TABLE_NAME, TRIAL_DRUG_TABLE_NAME):
        allowed_sources = (
            "'reported', 'derived', 'extracted'"
            if table_name == TRIAL_CONDITION_TABLE_NAME
            else "'reported', 'derived'"
        )
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {table_name} (
            nct_id TEXT NOT NULL,
            trial_version DATE NOT NULL,
            name TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ({allowed_sources})),
            mesh_id TEXT,
            PRIMARY KEY (nct_id, trial_version, source, name),
            FOREIGN KEY (nct_id, trial_version)
                REFERENCES {TRIAL_TABLE_NAME} (nct_id, trial_version) ON DELETE CASCADE
        )""")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table_name}_name ON {table_name}(name)")
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table_name}_mesh_id ON {table_name}(mesh_id)"
        )
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME} (
        condition_name TEXT NOT NULL,
        ontology TEXT NOT NULL CHECK (ontology <> ''),
        term_id TEXT NOT NULL CHECK (term_id <> ''),
        term_name TEXT,
        score DOUBLE PRECISION,
        mapper_version TEXT,
        mapped_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (condition_name, ontology, term_id)
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_global_concept "
        f"ON {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME} (ontology, term_id)"
    )
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_CONDITION_NORMALIZATION_ATTEMPT_TABLE_NAME} (
        condition_name TEXT PRIMARY KEY,
        status TEXT NOT NULL CHECK (status IN ('no_match')),
        mapper_version TEXT,
        attempted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trial_condition_name_lower "
        f"ON {TRIAL_CONDITION_TABLE_NAME} (LOWER(name))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trial_condition_norm_global_term_name_lower "
        f"ON {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME} (LOWER(term_name))"
    )
    conn.execute(f"""CREATE TABLE IF NOT EXISTS trial_term_fallback (
        nct_id TEXT NOT NULL,
        trial_version DATE NOT NULL,
        linked_from_nct_id TEXT NOT NULL,
        linked_from_version DATE NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('previous', 'next')),
        reported_conditions_copied INTEGER NOT NULL DEFAULT 0,
        derived_conditions_copied INTEGER NOT NULL DEFAULT 0,
        reported_drugs_copied INTEGER NOT NULL DEFAULT 0,
        derived_drugs_copied INTEGER NOT NULL DEFAULT 0,
        terms_copied INTEGER NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (nct_id, trial_version),
        FOREIGN KEY (nct_id, trial_version)
            REFERENCES {TRIAL_TABLE_NAME} (nct_id, trial_version) ON DELETE CASCADE,
        CHECK (linked_from_nct_id = nct_id),
        CHECK (linked_from_version <> trial_version),
        CHECK (reported_conditions_copied >= 0 AND derived_conditions_copied >= 0
               AND reported_drugs_copied >= 0 AND derived_drugs_copied >= 0),
        CHECK (terms_copied >= 0 AND terms_copied =
               reported_conditions_copied + derived_conditions_copied
               + reported_drugs_copied + derived_drugs_copied)
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trial_term_fallback_donor "
        "ON trial_term_fallback (linked_from_nct_id, linked_from_version)"
    )
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_LOOKUP_TABLE_NAME} (
        nct_id TEXT PRIMARY KEY,
        last_checked_at TIMESTAMPTZ NOT NULL
    )""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_ALIAS_TABLE_NAME} (
        alias_nct_id TEXT PRIMARY KEY,
        canonical_nct_id TEXT NOT NULL
    )""")
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{TRIAL_ALIAS_TABLE_NAME}_canonical ON {TRIAL_ALIAS_TABLE_NAME}(canonical_nct_id)"
    )
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_SYNC_TABLE_NAME} (
        source TEXT PRIMARY KEY,
        last_synced_through DATE NOT NULL,
        last_updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def connect(read_only: bool = False, **kwargs) -> DbConnection:
    db_conn = db_connect(read_only=read_only, **kwargs)
    if not read_only:
        create_db_table(db_conn)
    return db_conn


def get_trial_sync_date(db_conn: DbConnection) -> str | None:
    """Return the global ClinicalTrials.gov sync watermark, if initialized."""
    row = db_conn.execute(
        f"SELECT last_synced_through FROM {TRIAL_SYNC_TABLE_NAME} WHERE source = %s",
        [TRIAL_SYNC_SOURCE],
    ).fetchone()
    return None if row is None else str(row["last_synced_through"])


def set_trial_sync_date(db_conn: DbConnection, sync_date: str) -> None:
    """Set the global ClinicalTrials.gov sync watermark."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sync_date):
        raise ValueError("sync_date must use YYYY-MM-DD")
    db_conn.execute(
        f"""
        INSERT INTO {TRIAL_SYNC_TABLE_NAME} (source, last_synced_through)
        VALUES (%s, %s)
        ON CONFLICT (source) DO UPDATE SET
            last_synced_through = GREATEST(
                {TRIAL_SYNC_TABLE_NAME}.last_synced_through, EXCLUDED.last_synced_through
            ),
            last_updated_at = CURRENT_TIMESTAMP
        """,
        [TRIAL_SYNC_SOURCE, sync_date],
    )


def _get_stored_trial_ids(db_conn: DbConnection) -> list[str]:
    """Return canonical NCT IDs already present in trial storage."""
    return [
        row["nct_id"]
        for row in db_conn.execute(
            f"SELECT DISTINCT nct_id FROM {TRIAL_TABLE_NAME} ORDER BY nct_id"
        ).fetchall()
    ]


def _current_db_date(db_conn: DbConnection) -> str:
    row = db_conn.execute("SELECT CURRENT_DATE AS current_date").fetchone()
    assert row is not None
    return str(row["current_date"])


def _resolve_trial_ids(db_conn: DbConnection, trial_ids: list[str]) -> dict[str, str]:
    """Return requested NCT IDs mapped to canonical storage IDs."""
    requested = [n.upper() for n in trial_ids]
    if not requested:
        return {}
    param_list = ", ".join(["%s"] * len(requested))
    aliases = {
        row["alias_nct_id"]: row["canonical_nct_id"]
        for row in db_conn.execute(
            f"SELECT alias_nct_id, canonical_nct_id FROM {TRIAL_ALIAS_TABLE_NAME} WHERE alias_nct_id IN ({param_list})",  # pyright: ignore[reportArgumentType]
            requested,
        ).fetchall()
    }
    return {nct_id: aliases.get(nct_id, nct_id) for nct_id in requested}


def upsert_trial_aliases(db_conn: DbConnection, aliases: dict[str, str]) -> None:
    """Persist alias mappings and migrate any legacy alias-keyed rows to canonical IDs."""
    aliases = {
        alias.upper(): canonical.upper()
        for alias, canonical in aliases.items()
        if alias and canonical and alias.upper() != canonical.upper()
    }
    if not aliases:
        return
    alias_ids = list(aliases)
    canonical_ids = [aliases[alias] for alias in alias_ids]
    db_conn.execute(
        f"INSERT INTO {TRIAL_ALIAS_TABLE_NAME} (alias_nct_id, canonical_nct_id) SELECT * FROM UNNEST(%s::text[], %s::text[]) ON CONFLICT (alias_nct_id) DO UPDATE SET canonical_nct_id = EXCLUDED.canonical_nct_id",
        [alias_ids, canonical_ids],
    )
    db_conn.execute(
        f"""
        INSERT INTO {TRIAL_TABLE_NAME} (text, nct_id, trial_version, overall_status, intervention_type, age, sex, json_data, last_updated_at)
        SELECT trial.text, alias.canonical_nct_id, trial.trial_version, trial.overall_status, trial.intervention_type, trial.age, trial.sex, trial.json_data, trial.last_updated_at
        FROM {TRIAL_TABLE_NAME} AS trial
        JOIN {TRIAL_ALIAS_TABLE_NAME} AS alias ON alias.alias_nct_id = trial.nct_id
        WHERE alias.alias_nct_id = ANY(%s::text[])
        ON CONFLICT (nct_id, trial_version) DO NOTHING
    """,
        [alias_ids],
    )
    db_conn.execute(
        f"UPDATE {TRIAL_TABLE_NAME} AS trial SET json_data = jsonb_set(trial.json_data, '{{protocolSection,identificationModule,nctId}}', to_jsonb(alias.canonical_nct_id::text), true) FROM {TRIAL_ALIAS_TABLE_NAME} AS alias WHERE alias.alias_nct_id = ANY(%s::text[]) AND trial.nct_id = alias.canonical_nct_id AND trial.json_data IS NOT NULL AND trial.json_data #>> '{{protocolSection,identificationModule,nctId}}' = alias.alias_nct_id",
        [alias_ids],
    )
    # Preserve version-specific terms when legacy alias-keyed documents are migrated.
    for table_name in (TRIAL_CONDITION_TABLE_NAME, TRIAL_DRUG_TABLE_NAME):
        db_conn.execute(
            f"""
            INSERT INTO {table_name} (nct_id, trial_version, name, source, mesh_id)
            SELECT alias.canonical_nct_id, term.trial_version, term.name, term.source, term.mesh_id
            FROM {table_name} AS term
            JOIN {TRIAL_ALIAS_TABLE_NAME} AS alias ON alias.alias_nct_id = term.nct_id
            WHERE alias.alias_nct_id = ANY(%s::text[])
            ON CONFLICT (nct_id, trial_version, source, name) DO NOTHING
            """,
            [alias_ids],
        )
    db_conn.execute(
        f"DELETE FROM {TRIAL_TABLE_NAME} AS trial USING {TRIAL_ALIAS_TABLE_NAME} AS alias WHERE alias.alias_nct_id = ANY(%s::text[]) AND trial.nct_id = alias.alias_nct_id",
        [alias_ids],
    )
    db_conn.execute(
        f"""
        INSERT INTO {TRIAL_LOOKUP_TABLE_NAME} (nct_id, last_checked_at)
        SELECT alias.canonical_nct_id, MAX(lookup.last_checked_at)
        FROM {TRIAL_LOOKUP_TABLE_NAME} AS lookup
        JOIN {TRIAL_ALIAS_TABLE_NAME} AS alias ON alias.alias_nct_id = lookup.nct_id
        WHERE alias.alias_nct_id = ANY(%s::text[])
        GROUP BY alias.canonical_nct_id
        ON CONFLICT (nct_id) DO UPDATE SET last_checked_at = GREATEST({TRIAL_LOOKUP_TABLE_NAME}.last_checked_at, EXCLUDED.last_checked_at)
    """,
        [alias_ids],
    )
    db_conn.execute(
        f"DELETE FROM {TRIAL_LOOKUP_TABLE_NAME} AS lookup USING {TRIAL_ALIAS_TABLE_NAME} AS alias WHERE alias.alias_nct_id = ANY(%s::text[]) AND lookup.nct_id = alias.alias_nct_id",
        [alias_ids],
    )


def _canonical_trial_id(trial: dict) -> tuple[str | None, str | None]:
    """Return the caller-visible and canonical IDs from a fetched trial record."""
    identification = trial.get("protocolSection", {}).get("identificationModule", {})
    requested = identification.get("nctId")
    aliases = identification.get("nctIdAliases", []) or []
    canonical = (
        aliases[0]
        if requested and aliases and requested in aliases and aliases[0] != requested
        else requested
    )
    return requested, canonical


def _get_trials_needing_refresh(
    db_conn: DbConnection, trial_ids: list[str], expiry_days: int | None = None
) -> set[str]:
    """Return canonical trial IDs missing from storage or whose live lookup is stale."""
    if not trial_ids:
        return set()
    if expiry_days is not None and expiry_days < 0:
        raise AssertionError("expiry_days cannot be negative")
    resolved = _resolve_trial_ids(db_conn, trial_ids)
    trial_ids = list(dict.fromkeys(resolved.values()))
    param_list = ", ".join(["%s"] * len(trial_ids))
    stored = {
        r["nct_id"]
        for r in db_conn.execute(
            f"SELECT DISTINCT nct_id FROM {TRIAL_TABLE_NAME} WHERE nct_id IN ({param_list})",  # pyright: ignore[reportArgumentType]
            trial_ids,
        ).fetchall()
    }
    refresh = set(trial_ids) - stored
    if expiry_days is not None:
        lookups = {
            r["nct_id"]: r["last_checked_at"]
            for r in db_conn.execute(
                f"SELECT nct_id, last_checked_at FROM {TRIAL_LOOKUP_TABLE_NAME} WHERE nct_id IN ({param_list})",  # pyright: ignore[reportArgumentType]
                trial_ids,
            ).fetchall()
        }
        refresh |= {n for n in trial_ids if n not in lookups}
        stale = {
            r["nct_id"]
            for r in db_conn.execute(
                f"SELECT nct_id FROM {TRIAL_LOOKUP_TABLE_NAME} WHERE nct_id IN ({param_list}) AND last_checked_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')",  # pyright: ignore[reportArgumentType]
                [*trial_ids, int(expiry_days)],
            ).fetchall()
        }
        refresh |= stale
    return refresh


def check_trial_documents_exist(
    db_conn: DbConnection, trial_ids: list[str], expiry_days: int | None = None
) -> set[str]:
    """Return requested trial IDs that do not currently need a live API refresh."""
    resolved = _resolve_trial_ids(db_conn, trial_ids)
    refresh = _get_trials_needing_refresh(db_conn, trial_ids, expiry_days)
    return {requested for requested, canonical in resolved.items() if canonical not in refresh}


def clear_nonlatest_trial_json(db_conn: DbConnection, trial_ids: list[str]) -> None:
    """Keep JSON only on the newest stored version for each requested trial."""
    trial_ids = sorted({trial_id.upper() for trial_id in trial_ids})
    if not trial_ids:
        return
    param_list = ", ".join(["%s"] * len(trial_ids))
    db_conn.execute(
        f"""
        UPDATE {TRIAL_TABLE_NAME} AS trial
        SET json_data = NULL
        WHERE trial.nct_id IN ({param_list})
          AND trial.json_data IS NOT NULL
          AND trial.trial_version < (
              SELECT MAX(latest.trial_version)
              FROM {TRIAL_TABLE_NAME} AS latest
              WHERE latest.nct_id = trial.nct_id
          )
        """,  # pyright: ignore[reportArgumentType]
        trial_ids,
    )


def _mark_trials_checked(db_conn: DbConnection, trial_ids: list[str]) -> None:
    rows = [(n.upper(),) for n in trial_ids]
    if not rows:
        return
    with db_conn.cursor() as cur:
        cur.executemany(
            f"""
            INSERT INTO {TRIAL_LOOKUP_TABLE_NAME} (nct_id, last_checked_at)
            VALUES (%s, CURRENT_TIMESTAMP)
            ON CONFLICT (nct_id) DO UPDATE
            SET last_checked_at = CURRENT_TIMESTAMP
            """,  # pyright: ignore[reportArgumentType]
            rows,
        )


def get_trial_documents_from_db(
    db_conn: DbConnection,
    nct_ids: list[str] | None = None,
    cutoff_date: str | None = None,
    chunk_size: int = 1000,
    progress_bar: bool = True,
) -> pd.DataFrame:
    """Return the latest stored version of each trial, masking canonical IDs behind requested aliases."""
    if cutoff_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cutoff_date):
        raise ValueError("cutoff_date must use YYYY-MM-DD")

    def fetch(chunk: list[str] | None) -> list[dict]:
        filters = []
        params: list[object] = []
        if chunk is not None:
            param_list = ", ".join(["%s"] * len(chunk))
            filters.append(f"nct_id IN ({param_list})")
            params.extend(chunk)
        if cutoff_date:
            filters.append("trial_version <= %s")
            params.append(cutoff_date)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        rows = db_conn.execute(
            f"SELECT DISTINCT ON (nct_id) * FROM {TRIAL_TABLE_NAME} {where} ORDER BY nct_id, trial_version DESC NULLS LAST, last_updated_at DESC",
            params,
        ).fetchall()  # pyright: ignore[reportArgumentType]
        return [dict(r) for r in rows]

    if nct_ids is None:
        return pd.DataFrame.from_records(fetch(None))
    nct_ids = [n.upper() for n in nct_ids]
    resolved = _resolve_trial_ids(db_conn, nct_ids)
    result: list[dict] = []
    for chunk_start in tqdm.tqdm(
        list(range(0, len(nct_ids), chunk_size)),
        desc=f"loading {len(nct_ids)} clinical trials in chunks of {chunk_size}",
        disable=not progress_bar,
    ):
        requested_chunk = nct_ids[chunk_start : chunk_start + chunk_size]
        canonical_chunk = list(dict.fromkeys(resolved[nct_id] for nct_id in requested_chunk))
        rows = {row["nct_id"]: row for row in fetch(canonical_chunk)}
        for requested in requested_chunk:
            canonical = resolved[requested]
            if canonical not in rows:
                continue
            row = dict(rows[canonical])
            row["nct_id"] = requested
            if isinstance(row.get("json_data"), dict):
                json_data = row["json_data"].copy()
                protocol = json_data.get("protocolSection", {}).copy()
                identification = protocol.get("identificationModule", {}).copy()
                identification["nctId"] = requested
                if requested != canonical:
                    aliases = identification.get("nctIdAliases", []) or []
                    identification["nctIdAliases"] = [canonical] + [
                        alias for alias in aliases if alias != canonical
                    ]
                protocol["identificationModule"] = identification
                json_data["protocolSection"] = protocol
                row["json_data"] = json_data
            result.append(row)
    return pd.DataFrame.from_records(result)


def _selected_trial_versions(db_conn: DbConnection, cutoff_date: str | None) -> list[dict]:
    """Fetch one version per trial and only the metadata needed for cheap filters."""
    cutoff_sql = "WHERE trial_version <= %s" if cutoff_date else ""
    return [
        dict(row)
        for row in db_conn.execute(
            f"""
            SELECT trial.nct_id, trial.trial_version,
                   trial.overall_status, trial.intervention_type,
                   trial.age, trial.sex
            FROM {TRIAL_TABLE_NAME} AS trial
            JOIN (
                SELECT nct_id, MAX(trial_version) AS trial_version
                FROM {TRIAL_TABLE_NAME}
                {cutoff_sql}
                GROUP BY nct_id
            ) AS latest USING (nct_id, trial_version)
            """,
            [cutoff_date] if cutoff_date else [],
        ).fetchall()
    ]


def _search_condition_keys(
    db_conn: DbConnection,
    table: str,
    name_column: str,
    names: list[str],
    eligible: list[tuple[str, object]],
) -> set[tuple[str, object]]:
    """Match names only against the already selected trial versions.

    Passing aligned arrays avoids a temporary table (and works with a read-only
    connection) and prevents matches in older, nonselected trial versions.
    """
    if not eligible:
        return set()
    ids, versions = zip(*eligible)
    rows = db_conn.execute(
        f"""
        SELECT DISTINCT term.nct_id, term.trial_version
        FROM {table} AS term
        JOIN UNNEST(%s::text[], %s::date[]) AS eligible(nct_id, trial_version)
          USING (nct_id, trial_version)
        WHERE LOWER(term.{name_column}) = ANY(%s::text[])
        """,
        [list(ids), list(versions), names],
    ).fetchall()
    return {(row["nct_id"], row["trial_version"]) for row in rows}


def _normalized_source_condition_names(
    db_conn: DbConnection, normalized_conditions: list[str]
) -> set[str]:
    """Resolve ontology labels to raw condition names independently of trial versions."""
    rows = db_conn.execute(
        f"""SELECT DISTINCT condition_name
            FROM {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME}
            WHERE LOWER(term_name) = ANY(%s::text[])""",
        [normalized_conditions],
    ).fetchall()
    return {row["condition_name"].lower() for row in rows}


def search_trials(
    conditions: Iterable[str],
    db_conn: DbConnection | None = None,
    cutoff_date: str | None = None,
    status: str | Iterable[str] | None = None,
    require_intervention: bool = False,
    sync: bool = True,
) -> pd.DataFrame:
    """Find trials by raw or normalized condition names, status and intervention.

    In order: choose the latest version per trial (or latest before cutoff),
    filter by overall status, optionally require a nonempty intervention type,
    and only then search raw names and ontology labels via reusable mappings. Return only the
    selected versions' lightweight metadata (nct_id, trial_version, overall_status,
    intervention_type, age, sex). Use get_trials() to retrieve full documents
    after client-side filtering. Name comparisons are exact and case-insensitive;
    the intervention filter uses the stored parsed field.

    By default, sync ClinicalTrials.gov when the saved watermark is behind the
    relevant date. Set ``sync=False`` to use only stored records.
    """
    if cutoff_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cutoff_date):
        raise ValueError(f"cutoff_date must use YYYY-MM-DD found: {cutoff_date}")
    if not isinstance(require_intervention, bool):
        raise TypeError("require_intervention must be a boolean")

    if isinstance(conditions, str):
        conditions = [conditions]
    terms = list(conditions)
    if any(not isinstance(condition, str) for condition in terms):
        raise TypeError("conditions must be strings")
    normalized_conditions = sorted(
        {condition.strip().lower() for condition in terms if condition.strip()}
    )
    if not normalized_conditions:
        return pd.DataFrame()

    statuses = None
    if status is not None:
        if isinstance(status, str):
            statuses_input = [status]
        elif isinstance(status, Iterable):
            statuses_input = list(status)
        else:
            raise TypeError("status must be a string or an iterable of strings")
        if any(not isinstance(value, str) for value in statuses_input):
            raise TypeError("status must be a string or an iterable of strings")
        statuses = {value.strip().upper() for value in statuses_input if value.strip()}
        if not statuses:
            return pd.DataFrame()

    conn = connect(read_only=True) if db_conn is None else db_conn
    try:
        if sync:
            watermark = get_trial_sync_date(conn)
            if watermark is None:
                raise RuntimeError(
                    "ClinicalTrials.gov sync watermark is not initialized; "
                    "import the Hugging Face history or pass sync=False for a "
                    "database-only lookup"
                )
            today = _current_db_date(conn)
            required_through = min(today, cutoff_date) if cutoff_date else today
            if watermark < required_through:
                logging.info(
                    "trial search: sync watermark %s is before %s; synchronizing before search",
                    watermark,
                    required_through,
                )
                update_changed_trials_in_db()

        selected = _selected_trial_versions(conn, cutoff_date)
        selected = [row for row in selected if row["overall_status"] != "WITHHELD"]
        if statuses is not None:
            selected = [
                row for row in selected if (row["overall_status"] or "").upper() in statuses
            ]
        if require_intervention:
            selected = [row for row in selected if (row["intervention_type"] or "").strip()]
        eligible = [(row["nct_id"], row["trial_version"]) for row in selected]
        if not eligible:
            return pd.DataFrame()

        # Resolve reusable ontology labels before consulting version-specific raw terms.
        # Both raw and mapped names are matched against the selected trial versions.
        source_names = _normalized_source_condition_names(conn, normalized_conditions)
        search_names = sorted(set(normalized_conditions) | source_names)
        keys = _search_condition_keys(
            conn, TRIAL_CONDITION_TABLE_NAME, "name", search_names, eligible
        )
        columns = ["nct_id", "trial_version", "overall_status", "intervention_type", "age", "sex"]
        matches = (row for row in selected if (row["nct_id"], row["trial_version"]) in keys)
        return pd.DataFrame.from_records(matches, columns=columns).sort_values(
            "nct_id", ignore_index=True
        )
    finally:
        if db_conn is None:
            conn.close()


def replace_trial_terms(
    db_conn: DbConnection,
    records: list[tuple[str, str, list[dict], list[dict]]],
    source: str | None = None,
) -> None:
    """Replace a batch of version-specific terms. Caller manages the transaction.

    Set source='reported' for history backfills; derived and extracted conditions
    are retained. With source=None replace all sources for that version.
    """
    if source not in (None, "reported", "derived", "extracted"):
        raise ValueError("source must be reported, derived, extracted, or None")
    if not records:
        return
    placeholders = ", ".join("(%s, %s)" for _ in records)
    keys = [item for nct_id, version, _, _ in records for item in (nct_id.upper(), version)]
    # A full exact-version re-extraction supersedes an inferred donor linkage.
    if source is None:
        db_conn.execute(
            f"DELETE FROM trial_term_fallback WHERE (nct_id, trial_version) IN ({placeholders})",
            keys,
        )
    tables = (
        (TRIAL_CONDITION_TABLE_NAME,)
        if source == "extracted"
        else (TRIAL_CONDITION_TABLE_NAME, TRIAL_DRUG_TABLE_NAME)
    )
    for table_name in tables:
        where_source = " AND source = %s" if source is not None else ""
        db_conn.execute(
            f"DELETE FROM {table_name} WHERE (nct_id, trial_version) IN ({placeholders})"
            + where_source,
            [*keys, *([source] if source else [])],
        )
    for table_name, index in ((TRIAL_CONDITION_TABLE_NAME, 2), (TRIAL_DRUG_TABLE_NAME, 3)):
        if table_name not in tables:
            continue
        with (
            db_conn.cursor() as cur,
            cur.copy(
                f"COPY {table_name} (nct_id, trial_version, name, source, mesh_id) FROM STDIN"
            ) as copy,
        ):
            for record in records:
                nct_id, version, conditions, drugs = record
                for term in conditions if index == 2 else drugs:
                    if source is None or term["source"] == source:
                        copy.write_row(
                            (nct_id.upper(), version, term["name"], term["source"], term["mesh_id"])
                        )

    # Shared normalizations are unchanged: each raw condition name refers to its
    # global mapping independently of the trial versions that contain it.


def batch_upsert_trial_documents(
    db_conn: DbConnection, df: pd.DataFrame, no_progress_bar: bool | None = None
):
    required = [
        "nct_id",
        "trial_version",
        "text",
        "overall_status",
        "json_data",
        "intervention_type",
        "age",
        "sex",
    ]
    for col in required:
        assert col in df.columns, f"input dataframe is missing required column: {col}"
    insert_df = df[required].copy()
    insert_df["nct_id"] = insert_df.nct_id.str.upper()
    assert not insert_df.duplicated(["nct_id", "trial_version"]).any(), (
        "(nct_id, trial_version) should be unique in the input dataframe"
    )
    insert_df["json_data"] = insert_df["json_data"].map(
        lambda value: None if value is None else Jsonb(value)
    )

    def upsert_documents() -> None:
        append_df_to_sql(
            insert_df,
            TRIAL_TABLE_NAME,
            db_conn,
            conflict_columns=["nct_id", "trial_version"],
            update_columns=[
                "text",
                "overall_status",
                "json_data",
                "intervention_type",
                "age",
                "sex",
            ],
            no_progress_bar=no_progress_bar,
        )

    # Legacy callers can still upsert documents alone, without clearing terms.
    if "conditions" not in df.columns and "drugs" not in df.columns:
        upsert_documents()
        return
    if "conditions" not in df.columns or "drugs" not in df.columns:
        raise ValueError("conditions and drugs must both be supplied")
    records = [
        (row.nct_id, str(row.trial_version), row.conditions, row.drugs)
        for row in df.itertuples(index=False)
    ]
    with db_conn.transaction():
        upsert_documents()
        replace_trial_terms(db_conn, records)


def _stored_versions_for_ids(db_conn: DbConnection, nct_ids: list[str]) -> set[tuple[str, str]]:
    """Fetch only version keys, not the potentially large trial documents."""
    if not nct_ids:
        return set()
    rows = db_conn.execute(
        f"SELECT nct_id, trial_version FROM {TRIAL_TABLE_NAME} WHERE nct_id = ANY(%s)", [nct_ids]
    ).fetchall()
    return {(str(row["nct_id"]), str(row["trial_version"])) for row in rows}


def is_withheld_trial(trial: dict) -> bool:
    """Identify trial records whose details are withheld from public access."""
    return (
        trial.get("protocolSection", {}).get("statusModule", {}).get("overallStatus") == "WITHHELD"
    )


def load_trials_to_db(
    db_conn: DbConnection,
    nct_ids: list[str],
    chunk_size: int = 100,
    only_missing: bool = True,
    expiry_days: int | None = None,
    force_refresh: bool = False,
    strict: bool = True,
    skip_existing_versions: bool = True,
) -> dict[str, int] | None:
    """Fetch current NCT records and insert versioned documents.

    Previously stored (nct_id, trial_version) records are skipped by default,
    preserving conditions, normalization mappings, and last_updated_at. Set
    skip_existing_versions=False only for an explicit full refresh or repair.
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    nct_ids = list(dict.fromkeys(n.upper() for n in nct_ids))
    refresh_ids = set(nct_ids)
    stats = {"new_trials": 0, "new_versions": 0, "unchanged_versions": 0}
    if only_missing:
        refresh_ids = _get_trials_needing_refresh(db_conn, nct_ids, expiry_days)
    if not refresh_ids:
        return stats if skip_existing_versions else None
    refresh_ids = sorted(refresh_ids)
    logging.info("fetching current data for %d trials", len(refresh_ids))
    for chunk_start in tqdm.tqdm(
        range(0, len(refresh_ids), chunk_size), desc="refreshing clinical trials in chunks"
    ):
        chunk_nct_ids = refresh_ids[chunk_start : chunk_start + chunk_size]
        if force_refresh:
            trials = get_trials_from_api(
                chunk_nct_ids, progress_bar=False, force_refresh=True, strict=strict
            )
        elif strict:
            trials = get_trials_from_api(chunk_nct_ids, progress_bar=False)
        else:
            trials = get_trials_from_api(chunk_nct_ids, progress_bar=False, strict=False)
        if not trials:
            continue
        fetched = []
        for trial in trials:
            requested_nct_id, nct_id = _canonical_trial_id(trial)
            if not nct_id:
                if strict:
                    raise ValueError("trial data is missing an NCT ID")
                logging.warning("trial data is missing an NCT ID")
                continue
            version = _get_trial_version(trial)
            fetched.append((trial, requested_nct_id, nct_id, version))
        existing = (
            _stored_versions_for_ids(db_conn, list({item[2] for item in fetched}))
            if skip_existing_versions
            else set()
        )
        existing_ids = {nct_id for nct_id, _ in existing}
        rows = []
        for trial, requested_nct_id, nct_id, version in fetched:
            if requested_nct_id and requested_nct_id != nct_id:
                upsert_trial_aliases(db_conn, {requested_nct_id: nct_id})
                identification = trial["protocolSection"]["identificationModule"]
                identification["nctId"] = nct_id
            if skip_existing_versions and (nct_id, version) in existing:
                stats["unchanged_versions"] += 1
                continue

            if is_withheld_trial(trial):
                logging.info("Storing withheld trial version: %s (%s)", nct_id, version)
                rows.append(
                    {
                        "nct_id": nct_id,
                        "trial_version": version,
                        "text": "",
                        "overall_status": "WITHHELD",
                        "json_data": trial,
                        "intervention_type": None,
                        "sex": None,
                        "age": None,
                        "conditions": [],
                        "drugs": [],
                    }
                )
                continue
            text = build_trial_document(trial)
            if text is None:
                if strict:
                    raise ValueError(f"failed to build trial document for {nct_id}")
                logging.warning("failed to build trial document for %s", nct_id)
                continue
            protocol = trial.get("protocolSection", {})
            rows.append(
                {
                    "nct_id": nct_id,
                    "trial_version": version,
                    "text": text,
                    "overall_status": protocol.get("statusModule", {}).get("overallStatus"),
                    "json_data": trial,
                    "intervention_type": parse_intervention_types(trial),
                    "sex": parse_trial_sex(trial),
                    "age": parse_trial_age(trial),
                    "conditions": extract_trial_conditions(trial),
                    "drugs": extract_trial_drugs(trial),
                }
            )
        if rows:
            batch_upsert_trial_documents(db_conn, pd.DataFrame.from_records(rows))
            clear_nonlatest_trial_json(db_conn, [row["nct_id"] for row in rows])
            if skip_existing_versions:
                stats["new_trials"] += sum(row["nct_id"] not in existing_ids for row in rows)
                stats["new_versions"] += sum(row["nct_id"] in existing_ids for row in rows)
        expected = {nct_id for _, _, nct_id, _ in fetched}
        if skip_existing_versions:
            expected_keys = {(nct_id, version) for _, _, nct_id, version in fetched}
            stored_keys = _stored_versions_for_ids(db_conn, sorted(expected))
            missing_keys = expected_keys - stored_keys
            missing = {nct_id for nct_id, _ in missing_keys}
            if missing_keys:
                message = f"trial versions fetched but not stored: {sorted(missing_keys)}"
                if strict:
                    raise RuntimeError(message)
                logging.warning(message)
        else:
            stored = set(
                get_trial_documents_from_db(db_conn, sorted(expected), progress_bar=False).get(
                    "nct_id", []
                )
            )
            missing = expected - stored
            if missing:
                message = f"trial documents were fetched but not stored successfully: {missing}"
                if strict:
                    raise RuntimeError(message)
                logging.warning(message)
        _mark_trials_checked(db_conn, sorted(expected - missing))
    logging.info(
        "trial ingestion: %d new trials, %d new versions, %d unchanged versions",
        stats["new_trials"],
        stats["new_versions"],
        stats["unchanged_versions"],
    )
    return stats if skip_existing_versions else None


def _normalize_trial_conditions_after_sync(db_conn: DbConnection) -> None:
    """Normalize unmapped trial conditions when the optional mapper is ready."""
    from ..trial_condition_normalization import (
        disease_index_exists,
        normalize_conditions,
        trial_term_mapper_available,
    )

    if not trial_term_mapper_available():
        return
    if not disease_index_exists():
        logging.warning(
            "trial_term_mapper is installed, but the disease normalization index has not "
            "been built. Trial condition normalization will be skipped. Build the index "
            "with: document-tools-trial-normalization --refresh-index"
        )
        return
    stats = normalize_conditions(db_conn)
    logging.info("trial condition normalization results: %s", stats)


def update_all_trials_in_db(
    db_conn: DbConnection | None = None, chunk_size: int = 100, strict: bool = True
) -> int:
    """Refresh every trial already stored and initialize the global sync watermark."""
    conn = connect() if db_conn is None else db_conn
    locked = False
    try:
        conn.execute("SELECT pg_advisory_lock(%s)", [TRIAL_SYNC_LOCK_KEY])
        locked = True
        trial_ids = _get_stored_trial_ids(conn)
        sync_date = _current_db_date(conn)
        if trial_ids:
            load_trials_to_db(
                conn,
                trial_ids,
                chunk_size=chunk_size,
                only_missing=False,
                force_refresh=True,
                strict=strict,
                skip_existing_versions=False,
            )
        _normalize_trial_conditions_after_sync(conn)
        if strict:
            set_trial_sync_date(conn, sync_date)
        else:
            logging.warning("not advancing the clinical-trial sync watermark because strict=False")
        return len(trial_ids)
    finally:
        try:
            if locked:
                # Session locks survive chunk commits; disconnects also release them.
                conn.execute("SELECT pg_advisory_unlock(%s)", [TRIAL_SYNC_LOCK_KEY])
        finally:
            if db_conn is None:
                conn.close()


def update_changed_trials_in_db(
    db_conn: DbConnection | None = None,
    chunk_size: int = 100,
    strict: bool = True,
    since_date: str | None = None,
    dry_run: bool = False,
) -> int:
    """Sync all new/changed NCT studies since the single durable watermark.

    Discovery is inclusive and uncached; stored version keys are not rewritten.
    A successful strict run advances the watermark to its fixed upper bound.
    A failed or dry-run sync never advances it.
    """
    conn = connect(read_only=dry_run) if db_conn is None else db_conn
    locked = False
    try:
        if not dry_run:
            logging.info("Waiting for ClinicalTrials.gov synchronization lock")
            conn.execute("SELECT pg_advisory_lock(%s)", [TRIAL_SYNC_LOCK_KEY])
            locked = True
        # Read after acquiring the lock: another updater may have finished while we waited.
        last_sync = get_trial_sync_date(conn)
        if last_sync is None:
            raise RuntimeError(
                "ClinicalTrials.gov watermark is not initialized; import the pinned "
                "Hugging Face history before running incremental sync"
            )
        since = since_date or last_sync
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            raise ValueError("since_date must use YYYY-MM-DD")
        if since > last_sync:
            raise ValueError("since_date cannot be later than the saved watermark")
        through = _current_db_date(conn)
        if through < last_sync:
            raise RuntimeError("database date is earlier than the saved sync watermark")
        if not dry_run and since_date is None and last_sync == through:
            logging.info("ClinicalTrials.gov is already synchronized through %s", through)
            return 0
        logging.info("ClinicalTrials.gov sync window: %s through %s (inclusive)", since, through)
        trial_ids = sorted(set(get_trials_updated_since(since, updated_through_date=through)))
        logging.info("ClinicalTrials.gov reports %d updated/new trials", len(trial_ids))
        if dry_run:
            for nct_id in trial_ids:
                print(nct_id)
            return len(trial_ids)
        if trial_ids:
            stats = load_trials_to_db(
                conn,
                trial_ids,
                chunk_size=chunk_size,
                only_missing=False,
                force_refresh=True,
                strict=strict,
            )
            logging.info("ClinicalTrials.gov sync results: %s", stats)
        _normalize_trial_conditions_after_sync(conn)
        if strict:
            set_trial_sync_date(conn, through)
            logging.info("advanced ClinicalTrials.gov sync watermark to %s", through)
        else:
            logging.warning("strict=False: leaving sync watermark unchanged")
        return len(trial_ids)
    finally:
        try:
            if locked:
                # Session locks survive chunk commits; disconnects also release them.
                conn.execute("SELECT pg_advisory_unlock(%s)", [TRIAL_SYNC_LOCK_KEY])
        finally:
            if db_conn is None:
                conn.close()


def get_trials(
    nct_ids: list[str],
    db_conn: DbConnection | None = None,
    expiry_days: int | None = None,
    cutoff_date: str | None = None,
    strict: bool = True,
) -> pd.DataFrame:
    """Return the latest stored version on or before the optional cutoff.

    Fetch entirely missing trials first. For historical reads, omit trials
    first publicly posted after the cutoff. Report missing historical versions
    separately from unavailable records or first-posted metadata.

    Live metadata is never substituted for historical trial text.
    """
    if cutoff_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cutoff_date):
        raise ValueError("cutoff_date must use YYYY-MM-DD")

    nct_ids = list(dict.fromkeys(n.strip().upper() for n in nct_ids))
    conn = connect() if db_conn is None else db_conn

    def first_posted_date(data: dict) -> str | None:
        status = data.get("protocolSection", {}).get("statusModule", {})
        posted = status.get("studyFirstPostDateStruct") or {}
        value = posted.get("date")
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return value
        return None

    try:
        load_trials_to_db(
            conn,
            nct_ids,
            only_missing=True,
            expiry_days=None if cutoff_date else expiry_days,
            force_refresh=bool(cutoff_date),
            strict=strict,
        )

        df = get_trial_documents_from_db(conn, nct_ids, cutoff_date=cutoff_date)
        found = set(df["nct_id"]) if not df.empty else set()
        missing = set(nct_ids) - found

        if missing and cutoff_date:
            latest = get_trial_documents_from_db(conn, sorted(missing), progress_bar=False)
            first_posted: dict[str, str] = {}

            for row in latest.to_dict("records"):
                data = row.get("json_data")
                if isinstance(data, dict):
                    value = first_posted_date(data)
                    if value:
                        first_posted[row["nct_id"]] = value

            # Existing document rows may lack JSON or first-posted dates.
            # only_missing=True does not refresh those rows.
            metadata_needed = sorted(missing - set(first_posted))
            if metadata_needed:
                logging.info("fetching first-posted metadata for %d trials", len(metadata_needed))
                trials = get_trials_from_api(metadata_needed, force_refresh=True, strict=strict)
                for trial in trials:
                    identification = trial.get("protocolSection", {}).get(
                        "identificationModule", {}
                    )
                    nct_id = identification.get("nctId")
                    value = first_posted_date(trial)
                    if nct_id in missing and value:
                        first_posted[nct_id] = value

            not_yet_public = {
                nct_id for nct_id, posted_date in first_posted.items() if posted_date > cutoff_date
            }
            if not_yet_public:
                logging.info(
                    "omitting %d trials first publicly posted after %s: %s",
                    len(not_yet_public),
                    cutoff_date,
                    {nct_id: first_posted[nct_id] for nct_id in sorted(not_yet_public)},
                )

            missing -= not_yet_public
            if missing:
                historical_gaps = missing & set(first_posted)
                unresolved = missing - historical_gaps
                message = (
                    f"failed to load trial versions on or before {cutoff_date}; "
                    f"trials public by cutoff but missing historical versions: "
                    f"{sorted(historical_gaps)}; "
                    f"trials with unavailable records or first-posted dates: "
                    f"{sorted(unresolved)}"
                )
                if strict:
                    raise KeyError(message)
                logging.warning(message)

        elif missing:
            message = (
                f"failed to load/retrieve the following {len(missing)} trials: {sorted(missing)}"
            )
            if strict:
                raise KeyError(message)
            logging.warning(message)

        # Withheld records were retrieved successfully, so exclude them only after
        # the missing-record checks have completed.
        if not df.empty:
            withheld = df["overall_status"].eq("WITHHELD").fillna(False)
            if withheld.any():
                logging.info("Excluding withheld trials: %s", df.loc[withheld, "nct_id"].tolist())
                df = df.loc[~withheld].reset_index(drop=True)

        return df
    finally:
        if db_conn is None:
            conn.close()
