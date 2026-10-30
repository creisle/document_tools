"""Tests for the extracted trial-condition backfill script."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "scripts/backfill_extracted_trial_conditions.py"
spec = importlib.util.spec_from_file_location("backfill_extracted_trial_conditions", SCRIPT)
assert spec is not None and spec.loader is not None
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def test_historical_backfill_reads_eligibility_and_title():
    rows = [
        {
            "nct_id": "NCT00000001",
            "trial_version": "2025-01-01",
            "text": "# Study\n\n## Eligibility Criteria\n\nInclusion Criteria:\nSolid Tumours\n\n## Conditions\n\nMelanoma",
        },
        {
            "nct_id": "NCT00000002",
            "trial_version": "2025-01-01",
            "text": "# Solid tumors\n\n## Eligibility Criteria\n\nMelanoma only",
        },
    ]
    assert script.matching_conditions(rows) == [
        ("NCT00000001", "2025-01-01", "Solid Tumor"),
        ("NCT00000002", "2025-01-01", "Solid Tumor"),
    ]


def test_historical_backfill_supports_solid_cancer():
    rows = [
        {
            "nct_id": "NCT00000004",
            "trial_version": "2025-01-01",
            "text": "## Eligibility Criteria\n\nHistologically confirmed ER+ and/or PR+ "
            "advanced or metastatic solid cancer including ovarian cancer "
            "(cohort 1), endometrial cancer (cohort 2), or breast cancer (cohort 3).",
        }
    ]
    assert script.matching_conditions(rows) == [("NCT00000004", "2025-01-01", "Solid Tumor")]
    assert "cancers?" in script.PREFILTER


def test_backfill_insert_is_idempotent_and_only_extracted():
    class Cursor:
        rowcount = 1

    class Conn:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append((sql, params))
            return Cursor()

    conn = Conn()
    assert (
        script.store_conditions(
            conn,
            [
                ("NCT00000001", "2025-01-01", "Solid Tumor"),
                ("NCT00000002", "2025-01-01", "Malignant Neoplasm"),
            ],
        )
        == 1
    )
    sql, params = conn.calls[0]
    assert "'extracted'" in sql
    assert "ON CONFLICT" in sql
    assert params == [
        ["NCT00000001", "NCT00000002"],
        ["2025-01-01", "2025-01-01"],
        ["Solid Tumor", "Malignant Neoplasm"],
    ]


def test_historical_backfill_supports_open_other_histology():
    rows = [
        {
            "nct_id": "NCT00000003",
            "trial_version": "2025-01-01",
            "text": "## Eligibility Criteria\n\niii) Malignancy of other histology with DDR2 mutation "
            "or inactivating B-RAF mutation",
        }
    ]
    assert script.matching_conditions(rows) == [("NCT00000003", "2025-01-01", "Malignant Neoplasm")]
    assert "other" in script.PREFILTER and "histolog" in script.PREFILTER


def test_solid_cancer_delta_backfill_uses_restricted_prefilter_and_existing_rows_check():
    class Result:
        rowcount = 1

        def __init__(self, rows=None, row=None):
            self.rows = rows or []
            self.row = row

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.row

    class Conn:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params=None):
            self.queries.append((sql, params))
            if "MAX(id)" in sql:
                return Result(row={"max_id": 2})
            if "SELECT trial.nct_id" in sql:
                return Result(
                    rows=[
                        {
                            "nct_id": "NCT00000099",
                            "trial_version": "2025-01-01",
                            "text": "## Eligibility Criteria\n\nInclusion Criteria:\n"
                            "Metastatic solid cancer or malignancy of other histology.",
                        }
                    ]
                )
            return Result()

    conn = Conn()
    assert script.backfill(conn, solid_cancer_only=True, batch_size=2) == (1, 1, 1)
    lookup_sql, lookup_params = conn.queries[1]
    assert "NOT EXISTS" in lookup_sql
    assert "existing.name = 'Solid Tumor'" in lookup_sql
    assert lookup_params == [0, 2, script.SOLID_CANCER_PREFILTER]
    insert_sql, insert_params = conn.queries[2]
    assert "ON CONFLICT" in insert_sql
    assert insert_params[2] == ["Solid Tumor"]


def test_solid_cancer_delta_dry_run_does_not_insert():
    class Result:
        def fetchall(self):
            return [
                {
                    "nct_id": "NCT00000099",
                    "trial_version": "2025-01-01",
                    "text": "## Eligibility Criteria\n\nInclusion Criteria:\nSolid cancer",
                }
            ]

    class Conn:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params=None):
            self.queries.append((sql, params))
            return Result()

    conn = Conn()
    assert script.backfill(conn, nct_id="nct00000099", dry_run=True, solid_cancer_only=True) == (
        1,
        1,
        0,
    )
    assert len(conn.queries) == 1
    assert conn.queries[0][1] == ["NCT00000099", script.SOLID_CANCER_PREFILTER]


def test_reported_condition_delta_backfill_sql():
    class Result:
        rowcount = 3

        def __init__(self, rows=None, count=None):
            self.rows = rows or []
            self.count = count

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return {"count": self.count}

    class Conn:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append((sql, params))
            if "SELECT DISTINCT reported.name" in sql:
                return Result(
                    rows=[
                        {"name": "KRAS p.G12C Mutant Advanced Solid Tumors"},
                        {"name": "BRAF V600E-mutated melanoma"},
                        {"name": "HER2-positive breast cancer"},
                        {"name": "Malignancy with BRAF V600E mutation"},
                    ]
                )
            return Result(count=3)

    conn = Conn()
    assert script.backfill_reported_conditions(conn, nct_id="nct03600883", dry_run=True) == 3
    assert len(conn.calls) == 2
    raw_sql, raw_params = conn.calls[0]
    assert "source = 'reported'" in raw_sql
    assert raw_params[1] == "NCT03600883"
    sql, params = conn.calls[1]
    assert "COUNT(DISTINCT" in sql
    assert set(params[1]) == {"Solid Tumor", "melanoma", "breast cancer"}
    assert script.backfill_reported_conditions(conn, nct_id="NCT03600883") == 3
    sql, params = conn.calls[-1]
    assert "ON CONFLICT" in sql and "'extracted'" in sql
    assert "trial_document" not in sql


def test_title_only_backfill_and_prefilter():
    class Result:
        rowcount = 1

        def __init__(self, rows=None, row=None):
            self.rows = rows or []
            self.row = row

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.row

    class Conn:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))
            if "MAX(id)" in sql:
                return Result(row={"max_id": 1})
            if "SELECT trial.nct_id" in sql:
                return Result(
                    rows=[
                        {
                            "nct_id": "NCT05848739",
                            "trial_version": "2026-01-01",
                            "text": "# Trial in Selected Advanced Unresectable and Metastatic Solid Tumors\n\n"
                            "## Eligibility Criteria\n\nNSCLC cohort only",
                        }
                    ]
                )
            return Result()

    conn = Conn()
    assert script.backfill(conn, titles_only=True, batch_size=1) == (1, 1, 1)
    sql, params = conn.calls[1]
    assert "NOT EXISTS" in sql
    assert "Solid Tumor" in sql
    assert params[-1] == script.TITLE_PREFILTER
    assert conn.calls[2][1][2] == ["Solid Tumor"]


def test_title_only_backfill_ignores_eligibility():
    rows = [
        {
            "nct_id": "NCT00000001",
            "trial_version": "2026-01-01",
            "text": "# Melanoma only\n\n## Eligibility Criteria\n\nSolid Tumors",
        }
    ]
    assert script.matching_conditions(rows, titles_only=True) == []
    rows[0]["text"] = "# Solid Tumor Study\n\n## Eligibility Criteria\n\nMelanoma only"
    assert script.matching_conditions(rows, titles_only=True) == [
        ("NCT00000001", "2026-01-01", "Solid Tumor")
    ]
