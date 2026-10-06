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
    assert bth._load_trial_aliases(conn, tmp_path, all_trials=True) == {
        "NCT99999999": "NCT05919264"
    }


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
    assert bth._load_trial_aliases(conn, tmp_path, all_trials=True) == {
        "NCT88888888": "NCT05919264"
    }


def test_load_trial_aliases_filters_to_cancer_trials_by_default(monkeypatch, tmp_path):
    conn = AliasDuckConnection(alias_rows=[("NCT99999999", "NCT05919264")])
    monkeypatch.setattr(
        bth, "_parquet_glob", lambda root, table: str(tmp_path / table / "*.parquet")
    )
    monkeypatch.setattr(
        bth,
        "_columns",
        lambda conn, path: {"nct_id", "id_alias"} if "id_aliases" in path else {"nct_id"},
    )
    bth._load_trial_aliases(conn, tmp_path, all_trials=False)
    assert "INNER JOIN cancer_trial_ids" in conn.calls[0]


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
