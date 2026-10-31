"""Shared trial-condition normalization import/export tests."""

import csv
from contextlib import contextmanager

import pytest

from document_tools.trial_condition_normalization import (
    export_conditions,
    import_mappings,
    parse_mappings,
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
    def __init__(self, *, missing=None, total=4, no_match_total=0):
        self.raw = [{"name": "Lung cancer"}]
        self.queries = []
        self.copied = []
        self.missing = missing
        self.total = total
        self.no_match_total = no_match_total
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
        if "INSERT INTO trial_condition_normalization_attempt" in sql:
            return FakeResult({"total": self.no_match_total})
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
    assert result == {"input_rows": 1, "mappings": 15, "no_matches": 0}
    statements = "\n".join(conn.queries)
    assert "INSERT INTO trial_condition_normalization" in statements
    assert "SELECT name, ontology, term_id, term_name, score" in statements
    assert "FROM _new_trial_condition_mappings" in statements
    assert "n.condition_name = m.name" in statements
    assert "condition_source" not in statements
    assert "condition_mesh_id" not in statements
    assert conn.params == ("my-mapper-1",)


def test_import_blank_mapping_records_no_match(tmp_path):
    conn = FakeConn(total=0, no_match_total=1)
    path = tmp_path / "mapping.csv"
    write_csv(path, [dict(name="Lung cancer", ontology="", term_id="", term_name="", score="")])

    result = import_mappings(conn, path, mapper_version="test-mapper")

    assert result == {"input_rows": 1, "mappings": 0, "no_matches": 1}
    statements = "\n".join(conn.queries)
    assert "DELETE FROM trial_condition_normalization_attempt" in statements
    assert "INSERT INTO trial_condition_normalization_attempt" in statements


def test_import_rejects_unknown_condition_name(tmp_path):
    conn = FakeConn(missing={"name": "Unknown condition"})
    path = tmp_path / "mapping.csv"
    write_csv(
        path,
        [dict(name="Unknown condition", ontology="NCIT", term_id="C1", term_name="", score="")],
    )
    with pytest.raises(ValueError, match="not found"):
        import_mappings(conn, path)


class FakeMapper:
    def __init__(self, matches):
        self.matches = matches
        self.loaded = []
        self.searched = []

    def load(self, base_dir=None):
        self.loaded.append(base_dir)

    def search(self, name, top_k=5, min_similarity=None):
        self.searched.append((name, top_k, min_similarity))
        return self.matches.get(name, [])


def test_normalize_conditions_maps_only_unmapped_names(tmp_path):
    from document_tools.trial_condition_normalization import normalize_conditions

    class NormalizeConn(FakeConn):
        def execute(self, sql, params=None):
            self.queries.append(sql)
            self.params = params
            if "SELECT DISTINCT c.name" in sql:
                return FakeRows([{"name": "Lung cancer"}, {"name": "Unknown"}])
            if "SELECT m.name" in sql:
                return FakeResult(None)
            return FakeResult({"total": 1})

    mapper = FakeMapper(
        {
            "Lung cancer": [
                {
                    "ontology": "NCIT",
                    "concept_id": "C4878",
                    "preferred_name": "Lung Carcinoma",
                    "similarity": 0.97,
                }
            ],
            "Unknown": [],
        }
    )
    conn = NormalizeConn(total=1, no_match_total=1)
    stats = normalize_conditions(
        conn,
        mapper=mapper,
        mapper_version="test-mapper",
        base_dir=tmp_path,
        top_k=3,
        min_similarity=0.9,
    )

    assert stats == {"conditions": 2, "input_rows": 2, "mappings": 1, "no_matches": 1}
    assert mapper.loaded == [tmp_path]
    assert mapper.searched == [("Lung cancer", 3, 0.9), ("Unknown", 3, 0.9)]
    assert conn.copied == [
        ("Lung cancer", "NCIT", "C4878", "Lung Carcinoma", 0.97),
        ("Unknown", None, None, None, None),
    ]
    query = next(query for query in conn.queries if "SELECT DISTINCT c.name" in query)
    assert "trial_condition_normalization n" in query
    assert "trial_condition_normalization_attempt a" in query
    assert "a.status = 'no_match'" in query
    statements = "\n".join(conn.queries)
    assert "INSERT INTO trial_condition_normalization_attempt" in statements
    assert "SELECT DISTINCT name, 'no_match'" in statements


def test_normalize_conditions_defaults_to_min_similarity_0_5():
    from document_tools.trial_condition_normalization import normalize_conditions

    class NormalizeConn(FakeConn):
        def execute(self, sql, params=None):
            self.queries.append(sql)
            if "SELECT DISTINCT c.name" in sql:
                return FakeRows([{"name": "Lung cancer"}])
            if "SELECT m.name" in sql:
                return FakeResult(None)
            return FakeResult({"total": 1})

    mapper = FakeMapper({"Lung cancer": []})
    conn = NormalizeConn(no_match_total=1)

    normalize_conditions(conn, mapper=mapper, mapper_version="test-mapper")

    assert mapper.searched == [("Lung cancer", 5, 0.5)]


def test_normalize_conditions_can_remap_all_names():
    from document_tools.trial_condition_normalization import normalize_conditions

    class EmptyConn(FakeConn):
        def execute(self, sql, params=None):
            self.queries.append(sql)
            if "SELECT DISTINCT c.name" in sql:
                return FakeRows([])
            return super().execute(sql, params)

    conn = EmptyConn()
    mapper = FakeMapper({})
    assert normalize_conditions(conn, mapper=mapper, only_unmapped=False) == {
        "conditions": 0,
        "input_rows": 0,
        "mappings": 0,
        "no_matches": 0,
    }
    query = next(query for query in conn.queries if "SELECT DISTINCT c.name" in query)
    assert "NOT EXISTS" not in query
    assert mapper.loaded == []


class FakeRows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def test_refresh_index_cli_forwards_options(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    from document_tools import trial_condition_normalization as normalization

    calls = []
    gkb = ModuleType("trial_term_mapper.gkb")
    gkb.refresh = lambda **kwargs: calls.append(kwargs)
    monkeypatch.setitem(sys.modules, "trial_term_mapper.gkb", gkb)
    monkeypatch.setattr(
        "sys.argv",
        [
            "document-tools-trial-normalization",
            "--refresh-index",
            "--base-dir",
            str(tmp_path),
            "--batch-size",
            "16",
            "--rebuild",
            "--url",
            "https://graphkb.example/api",
            "--username",
            "user",
            "--password",
            "pass",
        ],
    )
    normalization.main()
    assert calls == [
        {
            "base_dir": str(tmp_path),
            "url": "https://graphkb.example/api",
            "username": "user",
            "password": "pass",
            "batch_size": 16,
            "rebuild": True,
        }
    ]


def test_existing_disease_index_can_be_loaded_and_searched():
    from document_tools.trial_condition_normalization import (
        disease_index_exists,
        trial_term_mapper_available,
    )

    if not trial_term_mapper_available():
        pytest.skip("trial-normalization optional dependencies are not installed")
    if not disease_index_exists():
        pytest.skip("trial_term_mapper disease index has not been built")

    from trial_term_mapper import SapBERTMapper

    mapper = SapBERTMapper()
    mapper.load()
    matches = mapper.search("lung cancer", top_k=1)

    assert len(matches) == 1
    assert matches[0]["concept_id"]
    assert matches[0]["preferred_name"]
