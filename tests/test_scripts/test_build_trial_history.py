import copy
import html
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "build_trial_history.py"
spec = importlib.util.spec_from_file_location("build_trial_history", SCRIPT)
assert spec is not None and spec.loader is not None
bth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bth)


class QueryResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class AliasDuckConnection:
    def __init__(self, alias_rows=(), obsolete_rows=()):
        self.alias_rows = list(alias_rows)
        self.obsolete_rows = list(obsolete_rows)
        self.calls = []

    def execute(self, sql):
        self.calls.append(sql)
        if "id_aliases" in sql:
            return QueryResult(self.alias_rows)
        if "is_obsolete" in sql:
            return QueryResult(self.obsolete_rows)
        raise AssertionError(sql)


def test_load_trial_aliases_reads_id_aliases(monkeypatch, tmp_path):
    conn = AliasDuckConnection(alias_rows=[("NCT99999999", "NCT05919264")])
    monkeypatch.setattr(
        bth, "_parquet_glob", lambda root, table: str(tmp_path / table / "*.parquet")
    )
    monkeypatch.setattr(
        bth,
        "_columns",
        lambda conn, path: {"nct_id", "id_alias"} if "id_aliases" in path else {"nct_id"},
    )
    assert bth._load_trial_aliases(conn, tmp_path) == {"NCT99999999": "NCT05919264"}


def test_load_trial_aliases_includes_obsolete_trial_mapping(monkeypatch, tmp_path):
    conn = AliasDuckConnection(obsolete_rows=[("NCT88888888", "NCT05919264")])
    monkeypatch.setattr(
        bth, "_parquet_glob", lambda root, table: str(tmp_path / table / "*.parquet")
    )
    monkeypatch.setattr(
        bth,
        "_columns",
        lambda conn, path: (
            {"nct_id", "id_alias"}
            if "id_aliases" in path
            else {"nct_id", "is_obsolete", "obsolete_by"}
        ),
    )
    assert bth._load_trial_aliases(conn, tmp_path) == {"NCT88888888": "NCT05919264"}


def test_history_snapshot_includes_id_aliases_table():
    assert "id_aliases" in bth.TABLES


def test_term_backfill_query_limits_to_stored_versions_and_drug_interventions(
    monkeypatch, tmp_path
):
    class Duck:
        pass

    schemas = {
        "core": {"nct_id", "nct_version", "last_update_post_date", "is_obsolete"},
        "conditions": {"nct_id", "nct_version", "condition"},
        "interventions": {"nct_id", "nct_version", "intervention_name", "intervention_type"},
    }
    monkeypatch.setattr(
        bth,
        "_columns",
        lambda conn, path: next(
            schema for table, schema in schemas.items() if f"/{table}/" in path
        ),
    )
    sql = bth._build_terms_query(Duck(), tmp_path)
    assert "JOIN existing_trial_versions" in sql
    assert "v.same_date_rank = 1" in sql
    assert "UPPER(\"intervention_type\") = 'DRUG'" in sql
    assert "read_parquet" in sql
    assert "arm_groups" not in sql
    assert "locations" not in sql
    assert "mesh_conditions" not in sql
    assert "mesh_interventions" not in sql


def test_unversioned_mesh_tables_are_not_joined_to_historical_versions():
    # Actual pinned dataset schema lacks nct_version for both MeSH tables.
    mesh_schema = {"nct_id", "mesh_id", "mesh_term", "is_obsolete", "obsolete_by"}
    assert "nct_version" not in mesh_schema
    assert "mesh_conditions" not in bth.TABLES
    assert "mesh_interventions" not in bth.TABLES


def test_derived_only_backfill_rejected_before_downloading(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["build_trial_history.py", "--backfill-derived"])
    monkeypatch.setattr(
        bth, "_prepare_source", lambda *a, **kw: pytest.fail("unexpected history download")
    )
    with pytest.raises(SystemExit) as error:
        bth.main()
    assert error.value.code == 2


def test_backfill_reported_terms_does_not_delete_derived(monkeypatch, tmp_path):
    class FakeDuck:
        def execute(self, sql):
            return self

        def fetchmany(self, size):
            if not hasattr(self, "done"):
                self.done = True
                return [("NCT00000001", "2026-02-01", ["Lung Cancer"], ["Cisplatin"])]
            return []

        def close(self):
            pass

    class FakeDb:
        def transaction(self):
            from contextlib import nullcontext

            return nullcontext()

        def close(self):
            pass

    fake_duck = FakeDuck()
    calls = []
    monkeypatch.setattr(bth.duckdb, "connect", lambda: fake_duck)
    monkeypatch.setattr(bth, "connect", FakeDb)
    monkeypatch.setattr(bth, "_register_existing_trial_versions", lambda *a: None)
    monkeypatch.setattr(bth, "_build_terms_query", lambda *a: "SELECT ...")
    monkeypatch.setattr(bth, "replace_trial_terms", lambda *a, **kw: calls.append((a, kw)))
    assert bth.backfill_history_terms(tmp_path) == 1
    assert calls[0][1] == {"source": "reported"}
    terms = calls[0][0][1][0]
    assert terms[2] == [{"name": "Lung Cancer", "source": "reported", "mesh_id": None}]
    assert terms[3] == [{"name": "Cisplatin", "source": "reported", "mesh_id": None}]


class BatchCursor:
    def __init__(self, batches):
        self.batches = iter(batches)

    def fetchmany(self, size):
        del size
        return next(self.batches, [])


class ExistingVersionsDbConnection:
    def execute(self, sql):
        assert "SELECT nct_id, trial_version FROM trial_document" in sql
        return BatchCursor(
            [
                [{"nct_id": "NCT00000001", "trial_version": "2024-01-01"}],
                [{"nct_id": "nct00000002", "trial_version": "2024-02-01"}],
            ]
        )


class ExistingVersionsDuckConnection:
    def __init__(self):
        self.calls = []
        self.registered = []
        self.unregistered = []

    def execute(self, sql):
        self.calls.append(sql)
        return self

    def register(self, name, df):
        self.registered.append((name, df.copy()))

    def unregister(self, name):
        self.unregistered.append(name)


class SqlRecorder:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return self


def test_delete_rebuilt_history_only_deletes_versions_covered_by_snapshot():
    conn = SqlRecorder()
    bth._delete_rebuilt_history(conn, "2025-04-11")
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "DELETE FROM trial_document WHERE trial_version <= %s" in sql
    assert params == ["2025-04-11"]


def test_clear_nonlatest_trial_json_is_single_set_based_cleanup():
    conn = SqlRecorder()
    bth._clear_nonlatest_trial_json(conn)
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "UPDATE trial_document AS trial" in sql
    assert "newer.trial_version > trial.trial_version" in sql
    assert params is None


def test_register_existing_trial_versions_batches_postgres_keys():
    duck = ExistingVersionsDuckConnection()
    count = bth._register_existing_trial_versions(
        duck, ExistingVersionsDbConnection(), batch_size=1
    )
    assert count == 2
    assert len(duck.registered) == 2
    assert duck.unregistered == ["existing_trial_versions_batch", "existing_trial_versions_batch"]
    assert any("CREATE TEMP TABLE existing_trial_versions" in sql for sql in duck.calls)
    assert any("CREATE INDEX idx_existing_trial_versions" in sql for sql in duck.calls)


def test_historical_nct03571204_html_is_converted_to_markdown():
    row = {
        "nct_id": "NCT03571204",
        "brief_title": "An Exploratory Study of Combination Therapy With 3BNC117 and 10-1074 in HIV-Infected Individuals",
        "official_title": None,
        "brief_summary": "<p>Background:</p><p>Human immunodeficiency virus (HIV) affects the immune system.</p><ul><li>on ART and willing to stop treatment for at least 28 weeks</li><li>OR not taking ART with low levels of HIV in the blood</li></ul>",
        "detailed_description": "<p>Recent advances in antibody cloning technologies have led to the discovery of highly potent antibodies.</p>",
        "eligibility_criteria": "<ul><li>INCLUSION CRITERIA:</li></ul><p>General Inclusion Criteria for both Groups:</p><ol><li>Age 18-65 years old.</li><li><p>Laboratory values within pre-defined limits at screening:</p><ol><li>Absolute neutrophil count >1,000/mm(3).</li><li>Hemoglobin levels >10.0 g/dL for men.</li></ol></li></ol>",
        "minimum_age": "18 Years",
        "maximum_age": "65 Years",
        "sex": "ALL",
        "overall_status": "RECRUITING",
        "locations": [
            {
                "facility": "National Institutes of Health Clinical Center",
                "city": "Bethesda",
                "state": "Maryland",
                "country": "United States",
            }
        ],
        "conditions": ["HIV"],
        "interventions": [
            {"name": "3BNC117 and 10-1074", "type": "BIOLOGICAL", "armGroupLabels": ["Group 1"]}
        ],
        "arm_groups": [
            {
                "label": "Group 1",
                "description": "<p>Both antibodies were administered at 30 mg/kg.</p>",
                "interventionNames": ["3BNC117 and 10-1074"],
            }
        ],
    }
    trial = bth._nested_trial(row)
    document = bth.build_trial_document(trial)
    assert document is not None
    assert document.startswith(
        "# An Exploratory Study of Combination Therapy With 3BNC117 and 10-1074 in HIV-Infected Individuals"
    )
    assert (
        "Background:\n\nHuman immunodeficiency virus (HIV) affects the immune system." in document
    )
    assert "* on ART and willing to stop treatment for at least 28 weeks" in document
    assert "* OR not taking ART with low levels of HIV in the blood" in document
    assert "1. Age 18-65 years old." in document
    assert "2. Laboratory values within pre-defined limits at screening:" in document
    assert "  1. Absolute neutrophil count >1,000/mm(3)." in document
    assert "  2. Hemoglobin levels >10.0 g/dL for men." in document
    assert "Both antibodies were administered at 30 mg/kg." in document
    assert "<p>" not in document
    assert "<ul>" not in document
    assert "<ol>" not in document
    assert "<li>" not in document
    assert "&#x2F;" not in document
    assert "&gt;" not in document


def test_historical_nct05245500_entities_are_decoded_in_all_trial_fields():
    row = {
        "nct_id": "NCT05245500",
        "brief_title": "A Phase 1/2 Multiple Expansion Cohort Trial",
        "official_title": None,
        "brief_summary": "Summary with A & B",
        "detailed_description": None,
        "eligibility_criteria": "CD4 > 200 cells/mm3",
        "minimum_age": "18 Years",
        "maximum_age": None,
        "sex": "ALL",
        "overall_status": "RECRUITING",
        "locations": [
            {
                "facility": "Hospital A & B",
                "city": "City/Town",
                "state": None,
                "country": "United States",
            }
        ],
        "conditions": ["Condition A & B"],
        "interventions": [{"name": "Drug A/B", "type": "DRUG", "armGroupLabels": ["Dose A & B"]}],
        "arm_groups": [
            {"label": "Dose A & B", "description": "Dose 1/2", "interventionNames": ["Drug A/B"]}
        ],
    }
    trial = bth._nested_trial(row)
    document = bth.build_trial_document(trial)
    assert document is not None
    assert document.startswith("# A Phase 1/2 Multiple Expansion Cohort Trial")
    assert "Summary with A & B" in document
    assert "CD4 > 200 cells/mm3" in document
    assert "Hospital A & B, City/Town, United States" in document
    assert "* Condition A & B" in document
    assert "* Drug A/B (arms: Dose A & B)" in document
    assert "### Dose A & B" in document
    assert "Dose 1/2" in document
    assert "&#x2F;" not in document
    assert "&amp;" not in document
    assert "&gt;" not in document


class CopyRecorder:
    def __init__(self):
        self.sql = None
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def copy(self, sql):
        self.sql = sql
        return self

    def write_row(self, row):
        self.rows.append(row)


class CopyConnection:
    def __init__(self):
        self.recorder = CopyRecorder()

    def cursor(self):
        return self.recorder


def test_copy_rebuilt_rows_uses_postgres_copy_and_skips_empty_rows():
    conn = CopyConnection()
    row = (
        "# Trial",
        "NCT00000001",
        "2025-01-01",
        "RECRUITING",
        "DRUG",
        "ADULT",
        None,
        '{"protocolSection": {}}',
    )
    assert bth._copy_rebuilt_rows(conn, [row, None]) == 1
    assert conn.recorder.sql is not None
    assert "COPY trial_document" in conn.recorder.sql
    assert conn.recorder.rows == [row]


def test_render_historical_row_builds_markdown_document():
    columns = [
        "nct_id",
        "nct_version",
        "version_date",
        "overall_status",
        "official_title",
        "brief_title",
        "brief_summary",
        "detailed_description",
        "eligibility_criteria",
        "minimum_age",
        "maximum_age",
        "sex",
        "is_latest",
        "conditions",
        "locations",
        "interventions",
        "arm_groups",
        "_total_rows",
    ]
    values = (
        "NCT03571204",
        "1",
        "2025-01-01",
        "RECRUITING",
        None,
        "Historical trial",
        "<p>Background</p>",
        None,
        "<ol><li>Age 18-65 years old.</li></ol>",
        "18 Years",
        "65 Years",
        "ALL",
        True,
        ["HIV"],
        [],
        [],
        [],
        1,
    )
    bth._init_render_worker(columns)
    rendered = bth._render_historical_row(values)
    assert rendered is not None
    assert rendered[0].startswith("# Historical trial")
    assert "<p>" not in rendered[0]
    assert "1. Age 18-65 years old." in rendered[0]
    assert rendered[1] == "NCT03571204"
    assert rendered[2] == "2025-01-01"
    assert "<p>" not in rendered[7]
    assert rendered[8] == [{"name": "HIV", "source": "reported", "mesh_id": None}]
    assert rendered[9] == []


API_VERSION_FIXTURES = [
    "NCT05673148",
    "NCT07140679",
    "NCT07844018",
    "NCT07854262",
    "NCT07854405",
    "NCT07854522",
    "NCT07854639",
    "NCT07855107",
    "NCT07855484",
]


def _api_trial_subset(trial: dict) -> dict:
    protocol = trial["protocolSection"]
    identification = protocol["identificationModule"]
    description = protocol.get("descriptionModule", {})
    eligibility = protocol.get("eligibilityModule", {})
    contacts = protocol.get("contactsLocationsModule", {})
    conditions = protocol.get("conditionsModule", {})
    arms = protocol.get("armsInterventionsModule", {})
    subset_identification = {
        "nctId": identification["nctId"],
        "briefTitle": identification.get("briefTitle"),
    }
    if identification.get("officialTitle"):
        subset_identification["officialTitle"] = identification["officialTitle"]
    subset_description = {}
    if description.get("briefSummary"):
        subset_description["briefSummary"] = description["briefSummary"]
    if description.get("detailedDescription"):
        subset_description["detailedDescription"] = description["detailedDescription"]
    subset_eligibility = {}
    for source, target in [
        ("eligibilityCriteria", "eligibilityCriteria"),
        ("minimumAge", "minimumAge"),
        ("maximumAge", "maximumAge"),
        ("sex", "sex"),
    ]:
        if eligibility.get(source):
            subset_eligibility[target] = eligibility[source]
    return {
        "protocolSection": {
            "identificationModule": subset_identification,
            "statusModule": {
                "overallStatus": protocol.get("statusModule", {}).get("overallStatus")
            },
            "descriptionModule": subset_description,
            "eligibilityModule": subset_eligibility,
            "contactsLocationsModule": {
                "locations": [
                    {
                        key: location.get(key)
                        for key in ["facility", "city", "state", "country"]
                        if location.get(key) is not None
                    }
                    for location in contacts.get("locations", []) or []
                ]
            },
            "conditionsModule": {"conditions": conditions.get("conditions", []) or []},
            "armsInterventionsModule": {
                "interventions": [
                    {
                        "name": intervention.get("name"),
                        "type": intervention.get("type"),
                        "armGroupLabels": intervention.get("armGroupLabels", []) or [],
                    }
                    for intervention in arms.get("interventions", []) or []
                ],
                "armGroups": [
                    {
                        "label": arm.get("label"),
                        "description": arm.get("description"),
                        "interventionNames": arm.get("interventionNames", []) or [],
                    }
                    for arm in arms.get("armGroups", []) or []
                ],
            },
        }
    }


def _escape_historical_value(value):
    if isinstance(value, str):
        return html.escape(value, quote=False)
    if isinstance(value, list):
        return [_escape_historical_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _escape_historical_value(item) for key, item in value.items()}
    return value


def _historical_row_from_api(trial: dict) -> dict:
    subset = _api_trial_subset(trial)["protocolSection"]
    identification = subset["identificationModule"]
    description = subset["descriptionModule"]
    eligibility = subset["eligibilityModule"]
    arms = subset["armsInterventionsModule"]
    row = {
        "nct_id": identification["nctId"],
        "brief_title": identification.get("briefTitle"),
        "official_title": identification.get("officialTitle"),
        "brief_summary": description.get("briefSummary"),
        "detailed_description": description.get("detailedDescription"),
        "eligibility_criteria": eligibility.get("eligibilityCriteria"),
        "minimum_age": eligibility.get("minimumAge"),
        "maximum_age": eligibility.get("maximumAge"),
        "sex": eligibility.get("sex"),
        "overall_status": subset["statusModule"].get("overallStatus"),
        "locations": subset["contactsLocationsModule"].get("locations", []),
        "conditions": subset["conditionsModule"].get("conditions", []),
        "interventions": arms.get("interventions", []),
        "arm_groups": arms.get("armGroups", []),
    }
    return _escape_historical_value(row)


@pytest.mark.parametrize("nct_id", API_VERSION_FIXTURES)
def test_historical_2026_10_02_versions_match_api_response(nct_id):
    api_path = Path(__file__).parent.parent / "data" / "api" / f"clinicaltrials_{nct_id}.json"
    api_trial = json.loads(api_path.read_text())
    assert (
        api_trial["protocolSection"]["statusModule"]["lastUpdatePostDateStruct"]["date"]
        == "2026-10-02"
    )
    expected = _api_trial_subset(api_trial)
    reconstructed = bth._nested_trial(_historical_row_from_api(api_trial))
    assert bth.build_trial_document(reconstructed) == bth.build_trial_document(expected)
    assert bth.parse_intervention_types(reconstructed) == bth.parse_intervention_types(expected)
    assert bth.parse_trial_age(reconstructed) == bth.parse_trial_age(expected)
    assert bth.parse_trial_sex(reconstructed) == bth.parse_trial_sex(expected)


def _load_api_fixture(nct_id: str) -> dict:
    api_path = Path(__file__).parent.parent / "data" / "api" / f"clinicaltrials_{nct_id}.json"
    return json.loads(api_path.read_text())


def _fetchone_dict(conn, sql: str, params: list[str]) -> dict | None:
    cursor = conn.execute(sql, params)
    row = cursor.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    columns = [getattr(description, "name", description[0]) for description in cursor.description]
    return dict(zip(columns, row, strict=True))


@pytest.fixture(scope="session")
def live_db():
    try:
        conn = bth.connect()
        conn.execute("SELECT 1")
    except Exception as exc:
        pytest.skip(f"live database unavailable: {exc}")
    try:
        yield conn
    finally:
        conn.close()


@pytest.mark.parametrize("nct_id", API_VERSION_FIXTURES)
def test_live_historical_versions_match_api_response(nct_id, live_db):
    api_trial = _load_api_fixture(nct_id)
    version_date = api_trial["protocolSection"]["statusModule"]["lastUpdatePostDateStruct"]["date"]
    row = _fetchone_dict(
        live_db,
        f"""
        SELECT
            text,
            overall_status,
            intervention_type,
            age,
            sex,
            json_data
        FROM {bth.TRIAL_TABLE_NAME}
        WHERE nct_id = %s
          AND trial_version = %s
        """,
        [nct_id, version_date],
    )
    if row is None:
        pytest.skip(f"{nct_id} {version_date} is not present in live database")
    actual_json = row["json_data"]
    if actual_json is not None:
        if isinstance(actual_json, str):
            actual_json = json.loads(actual_json)

        # versionHolder identifies the ClinicalTrials.gov dataset snapshot, not
        # the trial version, so it may differ between otherwise identical API
        # responses fetched on different days. Ignore only that volatile field.
        def without_version_holder(trial):
            trial = copy.deepcopy(trial)
            trial.get("derivedSection", {}).get("miscInfoModule", {}).pop("versionHolder", None)
            return trial

        assert without_version_holder(actual_json) == without_version_holder(api_trial)
    else:
        # Historical rows intentionally drop json_data once a newer version
        # exists. Their rendered/derived fields came from the Anamnesis subset.
        newer = _fetchone_dict(
            live_db,
            f"""
            SELECT trial_version
            FROM {bth.TRIAL_TABLE_NAME}
            WHERE nct_id = %s
              AND trial_version > %s
            ORDER BY trial_version
            LIMIT 1
            """,
            [nct_id, version_date],
        )
        assert newer is not None, (
            f"{nct_id} {version_date} has no json_data but no newer stored version exists"
        )
    # The historical import must render exactly the same document and derived
    # metadata as the corresponding full ClinicalTrials.gov API response.
    assert row["text"] == bth.build_trial_document(api_trial)
    assert row["overall_status"] == (api_trial["protocolSection"]["statusModule"]["overallStatus"])
    assert row["intervention_type"] == bth.parse_intervention_types(api_trial)
    assert row["age"] == bth.parse_trial_age(api_trial)
    assert row["sex"] == bth.parse_trial_sex(api_trial)


def test_full_historical_query_does_not_require_unversioned_mesh_tables(monkeypatch, tmp_path):
    schemas = {
        "core": {"nct_id", "nct_version", "last_update_post_date", "overall_status", "brief_title"},
        "conditions": {"nct_id", "nct_version", "condition"},
        "interventions": {"nct_id", "nct_version", "intervention_name", "intervention_type"},
        "locations": {"nct_id", "nct_version", "facility"},
        "arm_groups": {"nct_id", "nct_version", "arm_group_label"},
        "intervention_arm_links": {"nct_id", "nct_version", "intervention_name", "arm_group_label"},
        "id_aliases": {"nct_id", "id_alias"},
    }
    monkeypatch.setattr(
        bth,
        "_columns",
        lambda conn, path: next(val for key, val in schemas.items() if f"/{key}/" in path),
    )
    sql = bth._build_query(object(), tmp_path)
    assert "conditions_agg" in sql
    assert "interventions_agg" in sql
    assert "mesh_conditions" not in sql
    assert "mesh_interventions" not in sql


def test_historical_backfill_downloads_only_versioned_tables(monkeypatch):
    import sys

    requested = []
    monkeypatch.setattr(sys, "argv", ["build_trial_history.py", "--backfill-terms"])
    monkeypatch.setattr(
        bth,
        "_prepare_source",
        lambda local, revision, tables: requested.append((revision, tables)) or Path("/unused"),
    )
    monkeypatch.setattr(bth, "backfill_history_terms", lambda *args: 10)
    bth.main()
    assert requested == [("ea2b04c", ("core", "conditions", "interventions"))]


def test_nearest_version_fallback_ignores_extracted_conditions():
    history = (Path(__file__).parents[2] / "scripts/build_trial_history.py").read_text()
    assert "exact_conditions.source IN ('reported', 'derived')" in history
    assert "WHERE terms.source IN ('reported', 'derived')" in history
