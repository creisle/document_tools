import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "build_trial_history.py"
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
        "eligibility_criteria": "<ul><li>INCLUSION CRITERIA:</li></ul><p>General Inclusion Criteria for both Groups:</p><ol><li>Age 18-65 years old.</li><li><p>Laboratory values within pre-defined limits at screening:</p><ol><li>Absolute neutrophil count &gt;1,000/mm(3).</li><li>Hemoglobin levels &gt;10.0 g&#x2F;dL for men.</li></ol></li></ol>",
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
                "description": "<p>Both antibodies were administered at 30 mg&#x2F;kg.</p>",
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
