"""Mapper-agnostic version-specific normalization export/import tests."""

import csv
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts.load_trial_condition_normalizations import (
    export_conditions,
    parse_mappings,
    import_mappings,
)

FIELDS = ["name", "ontology", "term_id", "term_name", "score"]


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_parse_mappings_multiple_ontologies_and_unmapped(tmp_path):
    path = tmp_path / "mappings.csv"
    write_csv(
        path,
        [
            dict(
                name="Breast cancer",
                ontology="NCIT",
                term_id="NCIT:C4872",
                term_name="Breast Carcinoma",
                score="0.97",
            ),
            dict(
                name="Breast cancer",
                ontology="MONDO",
                term_id="MONDO:0004992",
                term_name="Breast cancer",
                score="",
            ),
            dict(name="Neoplasms", ontology="", term_id="", term_name="", score=""),
        ],
    )
    rows = list(parse_mappings(path))
    assert len(rows) == 3
    assert rows[0] == ("Breast cancer", "NCIT", "NCIT:C4872", "Breast Carcinoma", 0.97)
    assert rows[1][1] == "MONDO"
    assert rows[-1][1:3] == (None, None)


def test_reject_duplicate_and_nonfinite_scores(tmp_path):
    path = tmp_path / "mappings.csv"
    a = dict(name="A", ontology="NCIT", term_id="C1", term_name="", score="0.8")
    write_csv(path, [a, a])
    with pytest.raises(ValueError, match="duplicate"):
        list(parse_mappings(path))
    write_csv(path, [{**a, "score": "nan"}])
    with pytest.raises(ValueError, match="finite"):
        list(parse_mappings(path))


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        self.conn.queries.append(sql)

    def fetchmany(self, size):
        rows, self.conn.raw = self.conn.raw, []
        return rows

    def copy(self, sql):
        self.conn.queries.append(sql)
        return FakeCopy(self.conn)


class FakeCopy:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def write_row(self, row):
        self.conn.copied.append(row)


class FakeConn:
    def __init__(self, *, missing=None, total=4):
        self.raw = [{"name": "Lung cancer"}]
        self.queries = []
        self.copied = []
        self.missing = missing
        self.total = total
        self.transacted = False

    def cursor(self):
        return FakeCursor(self)

    @contextmanager
    def transaction(self):
        self.transacted = True
        yield

    def execute(self, sql, params=None):
        self.queries.append(sql)
        self.params = params
        if "SELECT m.name" in sql:
            return FakeResult(self.missing)
        return FakeResult({"total": self.total})


class FakeResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


def test_export_unique_names(tmp_path):
    conn = FakeConn()
    path = tmp_path / "conditions.csv"
    assert export_conditions(conn, path) == 1
    with path.open() as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0]) == FIELDS
    assert rows[0]["name"] == "Lung cancer"
    assert "SELECT DISTINCT name" in conn.queries[0]


def test_import_stores_mappings_once_per_original_name(tmp_path):
    conn = FakeConn(total=15)
    path = tmp_path / "mapping.csv"
    write_csv(
        path,
        [
            dict(
                name="Lung cancer",
                ontology="NCIT",
                term_id="C4878",
                term_name="Lung Carcinoma",
                score="0.9",
            )
        ],
    )
    result = import_mappings(conn, path, mapper_version="my-mapper-1")
    assert conn.transacted
    assert conn.copied == [("Lung cancer", "NCIT", "C4878", "Lung Carcinoma", 0.9)]
    assert result == {"input_rows": 1, "mappings": 15}
    statements = "\n".join(conn.queries)
    assert "INSERT INTO trial_condition_normalization" in statements
    assert "SELECT name, ontology, term_id, term_name, score" in statements
    assert "FROM _new_trial_condition_mappings" in statements
    assert "n.condition_name = m.name" in statements
    assert "condition_source" not in statements
    assert "condition_mesh_id" not in statements
    assert conn.params == ("my-mapper-1",)


def test_schema_and_migration():
    root = Path(__file__).resolve().parents[1]
    sql = (root / "migrations" / "0009_add_trial_condition_normalization.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS trial_condition_normalization" in sql
    assert "PRIMARY KEY (nct_id, trial_version, condition_name, ontology, term_id)" in sql
    assert "ontology, term_id, trial_version, nct_id" in sql
    assert "condition_source" not in sql
    assert "condition_mesh_id" not in sql
    assert "ontology_source" not in sql
    assert (root / "migrations" / "0010_index_trial_condition_normalization_name.sql").exists()
    assert (root / "migrations" / "0011_index_trial_condition_lookup_names.sql").exists()
    migration = (
        root / "migrations" / "0012_unversion_trial_condition_normalization.sql"
    ).read_text()
    assert "RENAME TO trial_condition_normalization_versioned" in migration
    assert "PRIMARY KEY (condition_name, ontology, term_id)" in migration
    assert "DISTINCT ON (condition_name, ontology, term_id)" in migration
    assert "mapped_at DESC, trial_version DESC, nct_id DESC" in migration
    assert "DROP TABLE trial_condition_normalization_versioned;" in migration
    assert (root / "migrations" / "0012_unversion_trial_condition_normalization.down.sql").exists()
    code = (root / "src" / "document_tools" / "clients" / "clinical_trials.py").read_text()
    table = code.split("CREATE TABLE IF NOT EXISTS {TRIAL_CONDITION_NORMALIZATION_TABLE_NAME}", 1)[
        1
    ].split("CREATE TABLE IF NOT EXISTS trial_term_fallback", 1)[0]
    assert "PRIMARY KEY (condition_name, ontology, term_id)" in table
    assert "trial_version" not in table
    assert "ontology_source" not in table
    assert "condition_source" not in table
    assert "condition_mesh_id" not in table


def test_import_rejects_unknown_condition_name(tmp_path):
    conn = FakeConn(missing={"name": "Unknown condition"})
    path = tmp_path / "mapping.csv"
    write_csv(
        path,
        [dict(name="Unknown condition", ontology="NCIT", term_id="C1", term_name="", score="")],
    )
    with pytest.raises(ValueError, match="not found"):
        import_mappings(conn, path)
