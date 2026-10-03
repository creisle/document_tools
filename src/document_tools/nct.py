import json
import logging
import os
import re
import sqlite3
from typing import Literal, TypedDict

import pandas as pd
import tqdm

from .config import CACHE_DIR
from .ncbi.ncbi_util import BASE_DATA_FOLDER, setup_cached_session
from .util import append_df_to_sql

BASE_URL = "https://clinicaltrials.gov/api/v2"

TRIAL_TABLE_NAME = "trial_document"
TRIAL_BIOMARKER_TABLE_NAME = "trial_biomarker"
TRIAL_DB_FILE = os.path.join(
    BASE_DATA_FOLDER, "nct", "trials_db.sqlite"
)  # use sep DBs to avoid lock problems and keep files smaller
ONE_DAY = 60 * 60 * 24
ONE_WEEK = ONE_DAY * 7
CACHE_FILE = str(CACHE_DIR / "nct_requests_cache.sqlite")
DEFAULT_NCT_SESSION = setup_cached_session(
    cache_name=CACHE_FILE,
    urls_expire_after={
        "https://clinicaltrials.gov/api/v2": ONE_WEEK,
        "https://clinicaltrials.gov/api/int": ONE_DAY,  # status
    },
    cache_control=False,
    allowable_codes=(200, 404),
    per_second=10,
)


class TrialDocumentRow(TypedDict):
    id: int
    nct_id: str
    text: str
    json_data: str
    last_updated_at: str
    overall_status: str | None
    sex: Literal["ALL", "FEMALE", "MALE"] | None
    age: Literal["ADULT", "PEDIATRIC"] | None
    intervention_type: str | None


def build_trial_document(row: dict) -> str | None:
    title = row["protocolSection.identificationModule.officialTitle"]
    if not isinstance(title, str):
        title = row["protocolSection.identificationModule.briefTitle"]

    doc = [
        "# " + title,
        "",
        row["protocolSection.descriptionModule.briefSummary"],
        row.get("protocolSection.descriptionModule.detailedDescription", ""),
        "",
        "## Eligibility Criteria",
        "",
        row["protocolSection.eligibilityModule.eligibilityCriteria"],
        "",
    ]

    if len(doc) == 1:
        logging.warning(
            f"trial data has no description or eligiibility criteria. skipping building document: {row['nct_id']}"
        )
        return None

    # "protocolSection.contactsLocationsModule.locations"
    locations = []
    if hasattr(
        row.get("protocolSection.contactsLocationsModule.locations", ""), "__iter__"
    ):
        for location in row.get(
            "protocolSection.contactsLocationsModule.locations", ""
        ):
            locations.append(
                "* "
                + ", ".join(
                    [
                        location[k]
                        for k in ["facility", "city", "state", "country"]
                        if k in location and location[k] and not pd.isnull(location[k])
                    ]
                ),
            )

        if locations:
            doc.extend(["## Locations", "", *locations, ""])

    if hasattr(row.get("protocolSection.conditionsModule.conditions"), "__iter__"):
        doc.extend(
            [
                "## Conditions",
                "",
                *[f"* {c}" for c in row["protocolSection.conditionsModule.conditions"]],
                "",
            ]
        )

    if hasattr(
        row.get("protocolSection.armsInterventionsModule.interventions"), "__iter__"
    ):
        intervention_text = []
        for intervention in row[
            "protocolSection.armsInterventionsModule.interventions"
        ]:
            name = intervention["name"]
            arms = "; ".join(intervention.get("armGroupLabels", []))
            if arms:
                name += f" (arms: {arms})"
            intervention_text.append(f"* {name}")

        if intervention_text:
            doc.extend(
                [
                    "## Interventions",
                    "",
                    *intervention_text,
                    "",
                ]
            )

    if hasattr(
        row.get("protocolSection.armsInterventionsModule.armGroups"), "__iter__"
    ):
        arms = []
        for arm in row["protocolSection.armsInterventionsModule.armGroups"]:
            arm_text = f"### {arm['label']}"
            if arm.get("description"):
                arm_text += f"\n\n{arm['description']}"
            arm_interventions = []
            for intervention in arm.get("interventionNames", []):
                arm_interventions.append(f"* {intervention}")
            if arm_interventions:
                arm_text += "\n\n" + "\n".join(arm_interventions)
            arms.append(arm_text)
        arms = "\n\n".join(arms)
        if arms:
            doc.extend(
                [
                    "## Arms",
                    "",
                    arms,
                    "",
                ]
            )

    doc = [p for p in doc if not pd.isnull(p)]

    return "\n".join(doc)


def get_trial(nct_id: str, session=DEFAULT_NCT_SESSION, **sesion_get_kwargs) -> dict:
    """
    Fetch Data for a particular Trial ID from NCT (clinicaltrials.gov)
    """
    resp = session.get(BASE_URL + "/studies/" + nct_id, **sesion_get_kwargs)
    resp.raise_for_status()
    resp = resp.json()
    if resp["protocolSection"]["identificationModule"]["nctId"] != nct_id:
        assert (
            nct_id.upper()
            in resp["protocolSection"]["identificationModule"]["nctIdAliases"]
        )
        main_id = resp["protocolSection"]["identificationModule"]["nctId"]
        resp["protocolSection"]["identificationModule"]["nctIdAliases"] = [main_id] + [
            i
            for i in resp["protocolSection"]["identificationModule"]["nctIdAliases"]
            if i != main_id
        ]
        resp["protocolSection"]["identificationModule"]["nctId"] = nct_id.upper()
    return resp


def get_trials_from_api(nct_ids: list[str], progress_bar=True) -> list[dict]:
    trials = []
    failures = []
    for i in tqdm.tqdm(
        nct_ids, desc="fetching clinical trial data", disable=(not progress_bar)
    ):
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


def get_trial_pmids(trial_ids: list[str]):
    df = pd.json_normalize(get_trials_from_api(trial_ids))

    pmid_df = df.explode("protocolSection.referencesModule.references")
    pmid_df["pmid"] = pmid_df["protocolSection.referencesModule.references"].str["pmid"]  # type: ignore
    pmid_df["nct_id"] = pmid_df["protocolSection.identificationModule.nctId"]
    pmid_df = pmid_df[~pmid_df.pmid.isna()]

    return pmid_df[["pmid", "nct_id"]]


def get_open_cancer_trial_ids(session=DEFAULT_NCT_SESSION) -> list[str]:
    """
    Get cancer related trials that are are retcruiting or will be recruiting

    record format: {'protocolSection': {'identificationModule': {'nctId': 'NCT####'}}}
    """
    result = []
    nextPageToken = None
    query_params = {
        "filter.overallStatus": "NOT_YET_RECRUITING,RECRUITING",
        "filter.advanced": "AREA[StudyType]Interventional",
        "query.cond": "cancer",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    while True:
        if nextPageToken is not None:
            query_params["pageToken"] = nextPageToken
        resp = session.get(BASE_URL + "/studies", params=query_params)
        resp.raise_for_status()
        data = resp.json()
        nextPageToken = data.get("nextPageToken")

        result.extend(
            [
                r["protocolSection"]["identificationModule"]["nctId"]
                for r in data["studies"]
            ]
        )
        if not nextPageToken:
            break

    return result


def get_all_cancer_trial_ids(session=DEFAULT_NCT_SESSION) -> list[str]:
    """
    Get cancer related trials that are are retcruiting or will be recruiting

    record format: {'protocolSection': {'identificationModule': {'nctId': 'NCT####'}}}
    """
    result = []
    nextPageToken = None
    query_params = {
        "filter.advanced": "AREA[StudyType]Interventional",
        "query.cond": "cancer",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    while True:
        if nextPageToken is not None:
            query_params["pageToken"] = nextPageToken
        resp = session.get(BASE_URL + "/studies", params=query_params)
        resp.raise_for_status()
        data = resp.json()
        nextPageToken = data.get("nextPageToken")

        result.extend(
            [
                r["protocolSection"]["identificationModule"]["nctId"]
                for r in data["studies"]
            ]
        )
        if not nextPageToken:
            break

    return result


def get_trials_updated_since(
    updated_after_date: str, session=DEFAULT_NCT_SESSION
) -> list[str]:
    """
    Get cancer related trials that are are retcruiting or will be recruiting
    """
    assert updated_after_date
    assert re.match(r"^\d{4}-\d\d-\d\d$", updated_after_date)
    result = []
    nextPageToken = None
    query_params = {
        "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{updated_after_date},MAX]",
        "fields": "NCTId",
        "pageSize": 1000,
    }
    while True:
        if nextPageToken is not None:
            query_params["pageToken"] = nextPageToken
        resp = session.get(BASE_URL + "/studies", params=query_params)
        resp.raise_for_status()
        data = resp.json()
        nextPageToken = data.get("nextPageToken")
        result.extend(
            [
                r["protocolSection"]["identificationModule"]["nctId"]
                for r in data["studies"]
            ]
        )
        if not nextPageToken:
            break
    return result


def get_trial_status_at_date(
    trial_id: str, cutoff_date: str, session=DEFAULT_NCT_SESSION
) -> str | None:
    # TODO: fetch direct from cache first, if the history has a change date after the cut-off do not need to refetch
    assert re.match(r"^\d{4}-\d\d-\d\d$", cutoff_date)
    # URL pointing to the web UI revision history index
    history_url = f"https://clinicaltrials.gov/api/int/studies/{trial_id}?history=true"

    try:
        response = session.get(history_url, only_if_cached=True)  # pyright: ignore[reportCallIssue]
        response.raise_for_status()
        changes = response.json()["history"]["changes"]
        if (
            response.created_at >= cutoff_date
            or max(changes, key=lambda c: c["date"]) >= cutoff_date
        ):
            changes = [c for c in changes if c["date"] <= cutoff_date]
            if not changes:
                return None
            return changes[-1]["status"]
    except Exception:
        pass

    # fallback if its not cached or if the history is not new enough
    response = session.get(history_url)
    response.raise_for_status()
    changes = response.json()["history"]["changes"]
    changes = [c for c in changes if c["date"] <= cutoff_date]
    if not changes:
        return None
    return changes[-1]["status"]


def parse_intervention_types(
    data: dict,
    blacklisted_types=frozenset(["OTHER", "BEHAVIORAL", "DEVICE", "DIAGNOSTIC_TEST"]),
):
    """
    returns an empty string if there are no non-blacklisted intervention types
    """
    types = set()
    for intervention in (
        data.get("protocolSection", {})
        .get("armsInterventionsModule", {})
        .get("interventions", [])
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
    if re.match(r"(\d+) (week|month|day|minute|second)s?$", input_string):
        return 0
    logging.warning(f"unable to parse years from: {input_string}")
    return None


def parse_trial_age(
    data: dict, adult_age_cutoff: int = 18
) -> Literal["ADULT", "PEDIATRIC"] | None:
    min_years = _parse_years(
        data["protocolSection"]["eligibilityModule"].get("minimumAge")
    )
    max_years = _parse_years(
        data["protocolSection"]["eligibilityModule"].get("maximumAge")
    )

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
    """
    Given a trial document as text, find the location listing and reduce the specificty of the non-canadian locations to reduce overall length
    """
    m = re.search(
        r"^Locations\n\n(^[\*-] [^\n]+\n)+", trial_text, re.IGNORECASE | re.MULTILINE
    )
    if not m:
        logging.debug(
            f"failed to find trial location listings from trial text: {trial_text[:100]!r} . . ."
        )
        return trial_text
    prefix = trial_text[: m.start()]
    suffix = trial_text[m.end() :]

    locations = m.group(0).split("\n")[2:]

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
    new_location_text = ["Locations", ""]
    for loc in simple_locations:
        new_location_text.append("* " + loc)
    new_location_text = "\n".join(new_location_text) + "\n"
    return prefix + new_location_text + suffix


########### CACHE DATABASE METHODS


def create_db_table(conn: sqlite3.Connection):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TRIAL_TABLE_NAME} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text VARCHAR NOT NULL,
        nct_id VARCHAR NOT NULL,
        overall_status VARCHAR,
        intervention_type VARCHAR,
        age VARCHAR,
        sex VARCHAR,
        json_data VARCHAR NOT NULL,
        last_updated_at VARCHAR NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")

    for field in ["nct_id", "overall_status"]:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TRIAL_TABLE_NAME}_{field} ON {TRIAL_TABLE_NAME}({field})"
        )


def connect(db_file=TRIAL_DB_FILE, read_only=False, **kwargs):
    if not os.path.exists(db_file):
        db_conn = sqlite3.connect(db_file, **kwargs)
        try:
            logging.info(f"DB does not exist, initializing tables: {db_file}")
            create_db_table(db_conn)
        finally:
            db_conn.close()
    if read_only:
        db_file = f"file:{db_file}?mode=ro"
        kwargs["uri"] = True
    db_conn = sqlite3.connect(db_file, **kwargs)
    db_conn.row_factory = sqlite3.Row

    return db_conn


def check_trial_documents_exist(
    db_conn: sqlite3.Connection, trial_ids: list[str], expiry_days: int | None = None
) -> set[str]:
    param_list = ", ".join([f":param{i + 1}" for i in range(len(trial_ids))])

    filters = ""
    if expiry_days:
        if expiry_days < 0:
            raise AssertionError("expiry_days cannot be negative")
        expiry_days = int(expiry_days)
        filters = f" AND last_updated_at < datetime('now', '-{expiry_days} day');"

    found_ids = {
        r["nct_id"]
        for r in db_conn.execute(
            f"""SELECT nct_id FROM {TRIAL_TABLE_NAME}
        WHERE nct_id in ({param_list}){filters}""",
            list(trial_ids),
        ).fetchall()
    }
    found_ids -= {None, ""}
    return set(trial_ids) & found_ids


def get_trial_documents_from_db(
    db_conn: sqlite3.Connection, nct_ids=None, chunk_size: int = 1000
) -> pd.DataFrame:

    if nct_ids is None:
        # only get last version of trial document
        query = f"""SELECT t1.*
FROM {TRIAL_TABLE_NAME} t1
INNER JOIN (
    SELECT nct_id, MAX(last_updated_at) AS max_updated
    FROM {TRIAL_TABLE_NAME}
    GROUP BY nct_id
) t2 ON t1.nct_id = t2.nct_id AND t1.last_updated_at = t2.max_updated;"""
        return pd.DataFrame.from_records(
            [dict(r) for r in db_conn.execute(query).fetchall()]
        )

    else:
        # only get last version of trial document

        nct_ids = [n.upper() for n in nct_ids]  # casing matters
        result = []
        for chunk_start in tqdm.tqdm(
            list(range(0, len(nct_ids), chunk_size)),
            desc=f"loading {len(nct_ids)} clinical trials in chunks of {chunk_size}",
        ):
            chunk_nct_ids = nct_ids[chunk_start : chunk_start + chunk_size]
            param_list = ", ".join(
                [f":param{i + 1}" for i in range(len(chunk_nct_ids))]
            )
            query = f"""SELECT t1.*
FROM {TRIAL_TABLE_NAME} t1
INNER JOIN (
    SELECT nct_id, MAX(last_updated_at) AS max_updated
    FROM {TRIAL_TABLE_NAME}
    GROUP BY nct_id
) t2 ON t1.nct_id = t2.nct_id AND t1.last_updated_at = t2.max_updated
WHERE t1.nct_id IN ({param_list})"""
            chunk_records = [
                dict(r)
                for r in db_conn.execute(
                    query,
                    list(chunk_nct_ids),
                ).fetchall()
            ]
            result.extend(chunk_records)
        return pd.DataFrame.from_records(result)


def drop_trial_document_duplicates(db_conn: sqlite3.Connection):
    initial_nct_ids = {
        r["nct_id"] for r in db_conn.execute(f"SELECT nct_id from {TRIAL_TABLE_NAME}")
    }
    db_conn.execute(f"""DELETE FROM {TRIAL_TABLE_NAME}
WHERE (nct_id, id) NOT IN (
    SELECT nct_id, id
    FROM (
        SELECT
            nct_id,
            id,
            ROW_NUMBER() OVER (PARTITION BY nct_id ORDER BY last_updated_at DESC, id DESC) as rn
        FROM {TRIAL_TABLE_NAME}
    )
    WHERE rn = 1
);""")
    db_conn.commit()
    final_nct_ids = {
        r["nct_id"] for r in db_conn.execute(f"SELECT nct_id from {TRIAL_TABLE_NAME}")
    }
    assert initial_nct_ids == final_nct_ids, (
        f"initial_nct_ids - final_nct_ids: {initial_nct_ids - final_nct_ids}"
    )


def batch_upsert_trial_documents(
    db_conn: sqlite3.Connection,
    df: pd.DataFrame,
    dedup=True,
):
    for col in [
        "nct_id",
        "text",
        "overall_status",
        "json_data",
        "intervention_type",
        "age",
        "sex",
    ]:
        assert col in df.columns, f"input dataframe is missing required column: {col}"

    df["nct_id"] = df.nct_id.str.upper()
    assert df["nct_id"].nunique() == len(df), (
        "nct_id should be a unique index for the input dataframe"
    )
    rows_inserted = append_df_to_sql(
        df[
            [
                "nct_id",
                "text",
                "overall_status",
                "json_data",
                "intervention_type",
                "age",
                "sex",
            ]
        ],
        TRIAL_TABLE_NAME,
        db_conn,
    )
    assert rows_inserted == len(df)
    found = check_trial_documents_exist(db_conn, df.nct_id.unique().tolist())
    assert found == set(df.nct_id.unique())

    if dedup:
        drop_trial_document_duplicates(db_conn)

    db_conn.commit()


def load_trials_to_db(
    db_conn: sqlite3.Connection,
    nct_ids: list[str],
    chunk_size: int = 100,
    only_missing: bool = True,
    expiry_days: int | None = None,
):

    missing_nct_ids = [n.upper() for n in nct_ids]  # casing matters
    if only_missing:
        found = check_trial_documents_exist(db_conn, nct_ids, expiry_days=expiry_days)
        missing_nct_ids = list(set(nct_ids) - found)

    if not missing_nct_ids:
        return
    logging.info(
        f"fetching document data for {len(missing_nct_ids)} trials missing or expired from the DB"
    )
    for chunk_start in tqdm.tqdm(
        list(range(0, len(missing_nct_ids), chunk_size)),
        desc="adding clinical trials to DB in chunks",
    ):
        chunk_nct_ids = missing_nct_ids[chunk_start : chunk_start + chunk_size]
        trials = get_trials_from_api(chunk_nct_ids, progress_bar=False)
        df = pd.json_normalize(trials)
        assert len(df) == len(trials)
        if len(df) == 0:
            continue
        df["overall_status"] = df["protocolSection.statusModule.overallStatus"]
        df["json_data"] = trials  # type: ignore
        df["nct_id"] = df["protocolSection.identificationModule.nctId"]
        df["intervention_type"] = df.json_data.map(parse_intervention_types)
        df["sex"] = df.json_data.map(parse_trial_sex)
        df["age"] = df.json_data.map(parse_trial_age)
        df["json_data"] = df["json_data"].apply(lambda d: json.dumps(d))

        if set(chunk_nct_ids) != set(df.nct_id.unique()):
            logging.warning(
                f"failed to load some NCT IDs: {set(chunk_nct_ids) - set(df.nct_id.unique())}"
            )
        df["text"] = df.apply(build_trial_document, axis=1)
        batch_upsert_trial_documents(db_conn, df, dedup=False)

    found = check_trial_documents_exist(db_conn, nct_ids)
    if found != set(nct_ids):
        logging.warning(
            f"some trial IDs were not found after loading missing trials: {set(nct_ids) - found}"
        )

    drop_trial_document_duplicates(db_conn)

    dedup_found = check_trial_documents_exist(db_conn, nct_ids)
    assert dedup_found == found


def get_trials(
    nct_ids: list[str],
    db_conn: sqlite3.Connection | None = None,
    expiry_days: int | None = None,
) -> pd.DataFrame:
    """
    Returns Trial Documents from the db as a dataframe with the following columns
    - nct_id: trial id
    - id: DB primary key
    - overall_status: trial retruitment status
    - json_data: raw records from NCT
    - last_updated_at: the last time this trial was loaded/replaced
    - text: the md file built for this trial
    """
    nct_ids = [n.upper() for n in nct_ids]  # casing matters
    if db_conn is None:
        conn = connect()
    else:
        conn = db_conn
    try:
        load_trials_to_db(conn, nct_ids, only_missing=True, expiry_days=expiry_days)
        df = get_trial_documents_from_db(conn, nct_ids)
        missing = set(nct_ids) - set(df.nct_id.unique())
        if missing:
            logging.warning(f"failed to load/retrieve the following trials: {missing}")

        return df
    finally:
        if db_conn is None:
            conn.close()
