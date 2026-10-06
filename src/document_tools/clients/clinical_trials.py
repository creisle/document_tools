import logging
import re
from typing import Literal

import pandas as pd
import requests
import tqdm
from psycopg.types.json import Jsonb

from ..cache import setup_cached_session
from ..config import HTTP_CACHE_FILE
from ..db import append_df_to_sql
from ..db import connect as db_connect
from ..types import DbConnection

BASE_URL = "https://clinicaltrials.gov/api/v2"
TRIAL_TABLE_NAME = "trial_document"
TRIAL_BIOMARKER_TABLE_NAME = "trial_biomarker"
TRIAL_LOOKUP_TABLE_NAME = "trial_lookup"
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
            f"trial data has no description or eligibility criteria. skipping document: {nct_id}"
        )
        return None

    doc = [
        f"# {title}",
        "",
        brief_summary or "",
        detailed_description or "",
        "",
        "## Eligibility Criteria",
        "",
        eligibility_criteria or "",
        "",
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
        doc.extend(["## Locations", "", *locations, ""])

    conditions = conditions_module.get("conditions", []) or []
    if conditions:
        doc.extend(["## Conditions", "", *[f"* {c}" for c in conditions], ""])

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
        doc.extend(["## Interventions", "", *intervention_text, ""])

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
        doc.extend(["## Arms", "", "\n\n".join(arms), ""])

    return "\n".join(str(part) for part in doc if part is not None and not pd.isnull(part))


def get_trial(
    nct_id: str, session: requests.Session = DEFAULT_NCT_SESSION, **sesion_get_kwargs
) -> dict:
    """
    Fetch Data for a particular Trial ID from NCT (clinicaltrials.gov)
    """
    resp = session.get(BASE_URL + "/studies/" + nct_id, **sesion_get_kwargs)
    resp.raise_for_status()
    resp = resp.json()
    if resp["protocolSection"]["identificationModule"]["nctId"] != nct_id:
        assert nct_id.upper() in resp["protocolSection"]["identificationModule"]["nctIdAliases"]
        main_id = resp["protocolSection"]["identificationModule"]["nctId"]
        resp["protocolSection"]["identificationModule"]["nctIdAliases"] = [main_id] + [
            i
            for i in resp["protocolSection"]["identificationModule"]["nctIdAliases"]
            if i != main_id
        ]
        resp["protocolSection"]["identificationModule"]["nctId"] = nct_id.upper()
    return resp


def get_trials_from_api(nct_ids: list[str], progress_bar: bool = True) -> list[dict]:
    trials = []
    failures = []
    for i in tqdm.tqdm(nct_ids, desc="fetching clinical trial data", disable=(not progress_bar)):
        try:
            trials.append(get_trial(i))
        except Exception as err:
            logging.warning(f"failed to retrieve trial: {i}: {err}")
            failures.append(i)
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
    updated_after_date: str, session: requests.Session = DEFAULT_NCT_SESSION
) -> list[str]:
    """
    Get cancer related trials that are are retcruiting or will be recruiting
    """
    assert updated_after_date
    assert re.match(r"^\d{4}-\d\d-\d\d$", updated_after_date)
    result = []
    next_page_token = None
    query_params = {
        "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{updated_after_date},MAX]",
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
        r"^(?:#{1,6}\s*)?Locations\n\n(^[\\*-] [^\n]+\n)+", trial_text, re.IGNORECASE | re.MULTILINE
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
    for loc in simple_locations:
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
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_LOOKUP_TABLE_NAME} (
        nct_id TEXT PRIMARY KEY,
        last_checked_at TIMESTAMPTZ NOT NULL
    )""")


def connect(read_only: bool = False, **kwargs) -> DbConnection:
    db_conn = db_connect(read_only=read_only, **kwargs)
    if not read_only:
        create_db_table(db_conn)
    return db_conn


def _get_trials_needing_refresh(
    db_conn: DbConnection, trial_ids: list[str], expiry_days: int | None = None
) -> set[str]:
    """Return trials missing from storage or whose live lookup is stale.
    Historical preload rows intentionally do not populate ``trial_lookup``. A
    trial with historical versions but no lookup row is therefore refreshed
    once from the live API on the first current-data request.
    """
    if not trial_ids:
        return set()
    if expiry_days is not None and expiry_days < 0:
        raise AssertionError("expiry_days cannot be negative")
    trial_ids = [n.upper() for n in trial_ids]
    param_list = ", ".join(["%s"] * len(trial_ids))
    stored = {
        r["nct_id"]
        for r in db_conn.execute(
            f"SELECT DISTINCT nct_id FROM {TRIAL_TABLE_NAME} WHERE nct_id IN ({param_list})",  # pyright: ignore[reportArgumentType]
            trial_ids,
        ).fetchall()
    }
    lookup_sql = (
        f"SELECT nct_id, last_checked_at FROM {TRIAL_LOOKUP_TABLE_NAME} "
        f"WHERE nct_id IN ({param_list})"
    )
    lookups = {
        r["nct_id"]: r["last_checked_at"]
        for r in db_conn.execute(
            lookup_sql,  # pyright: ignore[reportArgumentType]
            trial_ids,
        ).fetchall()
    }
    refresh = set(trial_ids) - stored
    refresh |= {n for n in trial_ids if n not in lookups}
    if expiry_days is not None:
        stale = {
            r["nct_id"]
            for r in db_conn.execute(
                f"SELECT nct_id FROM {TRIAL_LOOKUP_TABLE_NAME} "
                f"WHERE nct_id IN ({param_list}) "
                "AND last_checked_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')",  # pyright: ignore[reportArgumentType]
                [*trial_ids, int(expiry_days)],
            ).fetchall()
        }
        refresh |= stale
    return refresh


def check_trial_documents_exist(
    db_conn: DbConnection, trial_ids: list[str], expiry_days: int | None = None
) -> set[str]:
    """Return trial IDs that do not currently need a live API refresh."""
    requested = {n.upper() for n in trial_ids}
    return requested - _get_trials_needing_refresh(db_conn, list(requested), expiry_days)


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
) -> pd.DataFrame:
    """Return the latest stored version of each trial, optionally as of a date."""
    if cutoff_date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cutoff_date):
        raise ValueError("cutoff_date must use YYYY-MM-DD")

    def fetch(chunk: list[str] | None) -> list[dict]:
        filters = []
        params: list[object] = []
        if chunk is not None:
            param_list = ", ".join(["%s"] * len(chunk))
            filters.append(f"nct_id IN ({param_list})")
            params.extend(chunk)
        if cutoff_date is not None:
            filters.append("trial_version <= %s")
            params.append(cutoff_date)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        rows = db_conn.execute(
            f"""
            SELECT DISTINCT ON (nct_id) *
            FROM {TRIAL_TABLE_NAME}
            {where}
            ORDER BY nct_id, trial_version DESC NULLS LAST, last_updated_at DESC
            """,  # pyright: ignore[reportArgumentType]
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    if nct_ids is None:
        return pd.DataFrame.from_records(fetch(None))
    nct_ids = [n.upper() for n in nct_ids]
    result: list[dict] = []
    for chunk_start in tqdm.tqdm(
        list(range(0, len(nct_ids), chunk_size)),
        desc=f"loading {len(nct_ids)} clinical trials in chunks of {chunk_size}",
    ):
        result.extend(fetch(nct_ids[chunk_start : chunk_start + chunk_size]))
    return pd.DataFrame.from_records(result)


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
    append_df_to_sql(
        insert_df,
        TRIAL_TABLE_NAME,
        db_conn,
        conflict_columns=["nct_id", "trial_version"],
        update_columns=["text", "overall_status", "json_data", "intervention_type", "age", "sex"],
        no_progress_bar=no_progress_bar,
    )


def load_trials_to_db(
    db_conn: DbConnection,
    nct_ids: list[str],
    chunk_size: int = 100,
    only_missing: bool = True,
    expiry_days: int | None = None,
):
    """Refresh current trial records and store them as immutable dated versions."""
    nct_ids = [n.upper() for n in nct_ids]
    refresh_ids = set(nct_ids)
    if only_missing:
        refresh_ids = _get_trials_needing_refresh(db_conn, nct_ids, expiry_days)
    if not refresh_ids:
        return
    refresh_ids = sorted(refresh_ids)
    logging.info(f"fetching current data for {len(refresh_ids)} missing or stale trials")
    successfully_checked: list[str] = []
    for chunk_start in tqdm.tqdm(
        list(range(0, len(refresh_ids), chunk_size)), desc="refreshing clinical trials in chunks"
    ):
        chunk_nct_ids = refresh_ids[chunk_start : chunk_start + chunk_size]
        trials = get_trials_from_api(chunk_nct_ids, progress_bar=False)
        if not trials:
            continue
        rows = []
        for trial in trials:
            protocol = trial.get("protocolSection", {})
            nct_id = protocol.get("identificationModule", {}).get("nctId")
            text = build_trial_document(trial)
            if not nct_id or text is None:
                continue
            rows.append(
                {
                    "nct_id": nct_id,
                    "trial_version": _get_trial_version(trial),
                    "text": text,
                    "overall_status": protocol.get("statusModule", {}).get("overallStatus"),
                    "json_data": trial,
                    "intervention_type": parse_intervention_types(trial),
                    "sex": parse_trial_sex(trial),
                    "age": parse_trial_age(trial),
                }
            )
            successfully_checked.append(nct_id)
        if rows:
            batch_upsert_trial_documents(db_conn, pd.DataFrame.from_records(rows))
            clear_nonlatest_trial_json(db_conn, [row["nct_id"] for row in rows])
        _mark_trials_checked(db_conn, successfully_checked)
        successfully_checked.clear()
    found = set(get_trial_documents_from_db(db_conn, nct_ids).get("nct_id", []))
    if found != set(nct_ids):
        logging.warning(f"some trial IDs were not found after refresh: {set(nct_ids) - found}")


def get_trials(
    nct_ids: list[str],
    db_conn: DbConnection | None = None,
    expiry_days: int | None = None,
    cutoff_date: str | None = None,
) -> pd.DataFrame:
    """Return one version per trial.
    With ``cutoff_date=None`` the newest stored version is returned after
    refreshing trials that have never been checked live or whose lookup is
    older than ``expiry_days``. Historical reads never call the live API and
    return the newest version on or before ``cutoff_date``.
    """
    nct_ids = [n.upper() for n in nct_ids]
    conn = connect() if db_conn is None else db_conn
    try:
        if cutoff_date is None:
            load_trials_to_db(conn, nct_ids, only_missing=True, expiry_days=expiry_days)
        df = get_trial_documents_from_db(conn, nct_ids, cutoff_date=cutoff_date)
        found = set(df.nct_id.unique()) if not df.empty else set()
        missing = set(nct_ids) - found
        if missing:
            logging.warning(f"failed to load/retrieve the following trials: {missing}")
        return df
    finally:
        if db_conn is None:
            conn.close()
