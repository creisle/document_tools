"""Term write operations are version-scoped and backfill can preserve derived terms."""

from contextlib import contextmanager

import pandas as pd

import document_tools.clients.clinical_trials as ct


class CopyRecorder:
    def __init__(self, sql):
        self.sql = sql
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def write_row(self, row):
        self.rows.append(row)


class CursorRecorder:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def copy(self, sql):
        result = CopyRecorder(sql)
        self.conn.copies.append(result)
        return result


class ConnRecorder:
    def __init__(self):
        self.calls = []
        self.copies = []
        self.transaction_count = 0

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def cursor(self):
        return CursorRecorder(self)

    @contextmanager
    def transaction(self):
        self.transaction_count += 1
        yield


def test_replace_trial_terms_limits_changes_to_versions_and_reported_source():
    conn = ConnRecorder()
    records = [
        ("nct00000001", "2025-01-01", [{"name": "Cancer", "source": "reported", "mesh_id": None}],
         [{"name": "Drug A", "source": "reported", "mesh_id": None}]),
        ("NCT00000001", "2025-06-01", [{"name": "Neoplasms", "source": "derived", "mesh_id": "D009369"}], []),
    ]
    ct.replace_trial_terms(conn, records, source="reported")
    assert len(conn.calls) == 2
    assert all("source = %s" in sql for sql, _ in conn.calls)
    assert all(params == ["NCT00000001", "2025-01-01", "NCT00000001", "2025-06-01", "reported"]
               for _, params in conn.calls)
    assert [copy.rows for copy in conn.copies] == [
        [("NCT00000001", "2025-01-01", "Cancer", "reported", None)],
        [("NCT00000001", "2025-01-01", "Drug A", "reported", None)],
    ]


def test_batch_upsert_trial_documents_writes_terms_with_transaction(monkeypatch):
    conn = ConnRecorder()
    inserted = []
    monkeypatch.setattr(ct, "append_df_to_sql", lambda df, *args, **kwargs: inserted.append(df.copy()))
    row = {
        "nct_id": "nct00000001", "trial_version": "2025-01-01", "text": "# Trial",
        "overall_status": "RECRUITING", "json_data": None, "intervention_type": "DRUG",
        "age": None, "sex": None,
        "conditions": [{"name": "Cancer", "source": "reported", "mesh_id": None}],
        "drugs": [{"name": "Drug A", "source": "reported", "mesh_id": None}],
    }
    ct.batch_upsert_trial_documents(conn, pd.DataFrame([row]))
    assert conn.transaction_count == 1
    assert inserted[0].iloc[0]["nct_id"] == "NCT00000001"
    assert conn.copies[0].rows[0][0:2] == ("NCT00000001", "2025-01-01")
    assert conn.copies[1].rows[0][2] == "Drug A"
