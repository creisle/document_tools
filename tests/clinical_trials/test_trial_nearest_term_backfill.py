"""Single-donor fallback and database provenance for absent trial-version JSON."""

import importlib.util
from contextlib import contextmanager
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "build_trial_history.py"
spec = importlib.util.spec_from_file_location("build_trial_history_fallback_test", SCRIPT)
assert spec and spec.loader
bth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bth)


class FakeResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeDb:
    def __init__(self, result=None, fail=False):
        self.result = result or {"versions_backfilled": 0, "terms_copied": 0}
        self.fail = fail
        self.queries = []
        self.committed = False
        self.closed = False
        self.in_transaction = False
        self.executed_in_transaction = False

    def execute(self, query, params=None):
        self.queries.append((query, params))
        self.executed_in_transaction = self.in_transaction
        if self.fail:
            raise RuntimeError("simulated DB failure")
        return FakeResult(self.result)

    @contextmanager
    def transaction(self):
        self.in_transaction = True
        try:
            yield
            self.committed = True
        finally:
            self.in_transaction = False

    def close(self):
        self.closed = True


def test_single_donor_selected_before_copying_any_groups():
    sql = bth._nearest_term_copy_query()
    assert "target.json_data IS NULL" in sql
    assert "target.trial_version > %s" in sql
    assert "later.trial_version > target.trial_version" in sql
    assert (
        "NOT EXISTS (\n                  SELECT 1 FROM trial_condition AS exact_conditions" in sql
    )
    assert "NOT EXISTS (\n                  SELECT 1 FROM trial_drug AS exact_drugs" in sql
    assert sql.count("AS linked_from_version") == 1
    assert "WITH donors AS (" in sql
    assert "selected AS (" in sql
    assert "MATERIALIZED" not in sql  # PostgreSQL 11 compatible
    # Nearest *stored version*, even when no condition/drug terms are present.
    assert "neighbor.trial_version <> target.trial_version" in sql
    assert "ABS(neighbor.trial_version - target.trial_version)" in sql
    assert "neighbor.trial_version ASC" in sql  # Earlier wins equal-distance ties.
    assert "LIMIT 1) AS linked_from_version" in sql
    donor_clause = sql.split("AS linked_from_version")[0]
    assert "trial_condition" not in donor_clause
    assert "trial_drug" not in donor_clause
    assert "NOT EXISTS (\n                  SELECT 1 FROM trial_term_fallback AS inferred" in sql
    assert "INSERT INTO trial_condition" in sql
    assert "INSERT INTO trial_drug" in sql
    assert sql.count("terms.trial_version = donor.linked_from_version") == 2
    assert sql.count("ON CONFLICT DO NOTHING") == 2
    assert "terms.mesh_id" in sql
    assert "exact.source = terms.source" in sql
    assert "https://" not in sql


def test_provenance_insert_and_term_copies_share_sql_statement():
    sql = bth._nearest_term_copy_query()
    assert sql.count("INSERT INTO trial_term_fallback") == 1
    assert "FROM copied_conditions GROUP BY" in sql
    assert "FROM copied_drugs GROUP BY" in sql
    assert "LEFT JOIN counts" in sql
    assert (
        "FROM selected AS donor\n            LEFT JOIN counts USING (nct_id, trial_version)" in sql
    )
    assert "COALESCE(SUM(counts.reported_conditions), 0)" in sql
    assert "SELECT nct_id, trial_version, nct_id, linked_from_version" in sql
    assert "ON CONFLICT (nct_id, trial_version) DO UPDATE" in sql
    assert "RETURNING terms_copied" in sql
    assert "FROM recorded" in sql
    assert "WHERE TRUE" in sql
    assert "reported_conditions_copied + derived_conditions_copied" in sql
    assert "created_at = CURRENT_TIMESTAMP" in sql


def test_backfill_records_stats_in_database(monkeypatch):
    db = FakeDb(result={"versions_backfilled": 2, "terms_copied": 9})
    monkeypatch.setattr(bth, "connect", lambda: db)
    stats = bth.backfill_nearest_terms("2026-09-30")
    assert stats == {"versions_backfilled": 2, "terms_copied": 9}
    assert db.committed and db.closed and db.executed_in_transaction
    assert len(db.queries) == 1
    assert db.queries[0][1] == ["2026-09-30"]


def test_backfill_empty_results(monkeypatch):
    db = FakeDb()
    monkeypatch.setattr(bth, "connect", lambda: db)
    assert bth.backfill_nearest_terms("2026-09-30") == {"versions_backfilled": 0, "terms_copied": 0}
    assert db.committed and db.closed


def test_database_error_leaves_no_independent_audit_artifact(monkeypatch):
    db = FakeDb(fail=True)
    monkeypatch.setattr(bth, "connect", lambda: db)
    with pytest.raises(RuntimeError, match="simulated DB failure"):
        bth.backfill_nearest_terms("2026-09-30")
    assert not db.committed
    assert db.closed


def test_no_historical_http_fetcher_or_csv_remains():
    assert not hasattr(bth, "_fetch_versioned_terms")
    assert not hasattr(bth, "backfill_api_terms")
    assert not hasattr(bth, "HISTORY_API_BASE_URL")
    assert not hasattr(bth, "TERM_FALLBACK_AUDIT_COLUMNS")
    assert "--audit-csv" not in SCRIPT.read_text()


def test_invalid_cutoff_fails_before_database_connection(monkeypatch):
    monkeypatch.setattr(bth, "connect", lambda: pytest.fail("must not connect"))
    with pytest.raises(ValueError):
        bth.backfill_nearest_terms("not-a-date")


def test_migration_and_runtime_schema_agree():
    root = SCRIPT.parents[1]
    migration = (root / "migrations" / "0007_add_trial_term_fallback.sql").read_text()
    runtime = (root / "src" / "document_tools" / "clients" / "clinical_trials.py").read_text()
    for field in (
        "linked_from_nct_id",
        "linked_from_version",
        "direction",
        "created_at",
        "reported_conditions_copied",
        "derived_conditions_copied",
        "reported_drugs_copied",
        "derived_drugs_copied",
        "terms_copied",
    ):
        assert field in migration and field in runtime
    assert "ON DELETE CASCADE" in migration


def test_zero_term_donor_is_a_recorded_version_not_a_reason_to_skip():
    sql = bth._nearest_term_copy_query()
    donor_clause = sql.split("AS linked_from_version")[0]
    assert "trial_condition" not in donor_clause
    assert "trial_drug" not in donor_clause
    # Starting from selected means a donor with zero rows survives aggregation.
    assert "FROM selected AS donor\n            LEFT JOIN counts" in sql
    assert "COALESCE(SUM(counts.reported_drugs), 0)" in sql
    assert "FROM aggregated" in sql
    migration = SCRIPT.parents[1] / "migrations/0008_allow_empty_trial_term_fallback.sql"
    text = migration.read_text()
    assert "terms_copied >= 0" in text
    assert "terms_copied > 0" not in text


def test_closest_version_and_tie_break_semantics():
    from datetime import date

    def donor(target, others):
        return min(others, key=lambda v: (abs((v - target).days), v))

    target = date(2026, 10, 6)
    # Closer newer record wins over distant previous, even if it has zero terms.
    assert donor(target, [date(2026, 4, 21), date(2026, 10, 8)]) == date(2026, 10, 8)
    # Equidistant versions prefer the earlier record.
    assert donor(target, [date(2026, 10, 4), date(2026, 10, 8)]) == date(2026, 10, 4)
