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
        (
            "nct00000001",
            "2025-01-01",
            [{"name": "Cancer", "source": "reported", "mesh_id": None}],
            [{"name": "Drug A", "source": "reported", "mesh_id": None}],
        ),
        (
            "NCT00000001",
            "2025-06-01",
            [{"name": "Neoplasms", "source": "derived", "mesh_id": "D009369"}],
            [],
        ),
    ]
    ct.replace_trial_terms(conn, records, source="reported")
    assert len(conn.calls) == 2
    assert all("source = %s" in sql for sql, _ in conn.calls[:2])
    keys = ["NCT00000001", "2025-01-01", "NCT00000001", "2025-06-01"]
    assert all(params == [*keys, "reported"] for _, params in conn.calls[:2])
    assert not any("trial_condition_normalization" in sql for sql, _ in conn.calls)
    assert [copy.rows for copy in conn.copies] == [
        [("NCT00000001", "2025-01-01", "Cancer", "reported", None)],
        [("NCT00000001", "2025-01-01", "Drug A", "reported", None)],
    ]


def test_replacing_trial_terms_does_not_write_shared_normalizations():
    conn = ConnRecorder()
    ct.replace_trial_terms(
        conn,
        [
            (
                "NCT00000001",
                "2025-01-01",
                [{"name": "Lung cancer", "source": "reported", "mesh_id": None}],
                [],
            )
        ],
    )
    statements = [sql for sql, _ in conn.calls]
    assert statements[0].startswith("DELETE FROM trial_term_fallback")
    assert "DELETE FROM trial_condition WHERE" in statements[1]
    assert "DELETE FROM trial_drug WHERE" in statements[2]
    assert not any("trial_condition_normalization" in sql for sql in statements)
    assert len(conn.copies) == 2


def test_empty_conditions_leave_shared_normalizations_untouched():
    conn = ConnRecorder()
    ct.replace_trial_terms(conn, [("NCT00000002", "2026-01-01", [], [])])
    assert not any("trial_condition_normalization" in sql for sql, _ in conn.calls)


def test_connect_ensures_global_condition_lookup_index():
    conn = ConnRecorder()
    ct.create_db_table(conn)
    assert any("idx_trial_condition_norm_global_term_name_lower" in sql for sql, _ in conn.calls)


def test_batch_upsert_trial_documents_writes_terms_with_transaction(monkeypatch):
    conn = ConnRecorder()
    inserted = []
    monkeypatch.setattr(
        ct, "append_df_to_sql", lambda df, *args, **kwargs: inserted.append(df.copy())
    )
    row = {
        "nct_id": "nct00000001",
        "trial_version": "2025-01-01",
        "text": "# Trial",
        "overall_status": "RECRUITING",
        "json_data": None,
        "intervention_type": "DRUG",
        "age": None,
        "sex": None,
        "conditions": [{"name": "Cancer", "source": "reported", "mesh_id": None}],
        "drugs": [{"name": "Drug A", "source": "reported", "mesh_id": None}],
    }
    ct.batch_upsert_trial_documents(conn, pd.DataFrame([row]))
    assert conn.transaction_count == 1
    assert inserted[0].iloc[0]["nct_id"] == "NCT00000001"
    assert conn.copies[0].rows[0][0:2] == ("NCT00000001", "2025-01-01")
    assert conn.copies[1].rows[0][2] == "Drug A"


def test_replace_extracted_conditions_does_not_touch_drug_terms():
    conn = ConnRecorder()
    ct.replace_trial_terms(
        conn,
        [
            (
                "NCT00000001",
                "2025-01-01",
                [{"name": "Solid Tumor", "source": "extracted", "mesh_id": None}],
                [],
            )
        ],
        source="extracted",
    )
    assert len(conn.copies) == 1
    assert len(conn.calls) == 1
    assert "DELETE FROM trial_condition" in conn.calls[0][0]
    assert "source = %s" in conn.calls[0][0]
    assert conn.copies[0].rows == [("NCT00000001", "2025-01-01", "Solid Tumor", "extracted", None)]


def test_new_trial_versions_store_extracted_solid_cancer_conditions(monkeypatch):
    """New NCTs and versions extract from eligibility and mutation-qualified labels."""
    import copy
    import json
    from pathlib import Path

    template = json.loads(
        (Path(__file__).parent.parent / "data/api/clinicaltrials_NCT05919264.json").read_text()
    )

    def trial(nct_id, version):
        record = copy.deepcopy(template)
        protocol = record["protocolSection"]
        protocol["identificationModule"]["nctId"] = nct_id
        protocol["statusModule"]["lastUpdatePostDateStruct"] = {"date": version}
        protocol["eligibilityModule"]["eligibilityCriteria"] = (
            "Inclusion Criteria:\nHistologically confirmed ER+ and/or PR+ "
            "advanced or metastatic solid cancer including ovarian, endometrial, "
            "or breast cancer.\nExclusion Criteria:\nOther restrictions."
        )
        protocol["conditionsModule"]["conditions"] = ["Breast Cancer"]
        if nct_id == "NCT00000002":
            protocol["eligibilityModule"]["eligibilityCriteria"] = (
                "Inclusion Criteria:\nAdvanced malignancy with KRAS p.G12C mutation."
            )
            protocol["conditionsModule"]["conditions"] = [
                "KRAS p.G12C Mutant Advanced Solid Tumors"
            ]
        return record

    fetched = [
        trial("NCT00000001", "2026-10-18"),  # brand-new trial
        trial("NCT00000002", "2026-10-18"),  # new version of an existing trial
        trial("NCT00000003", "2026-10-17"),  # unchanged trial version
    ]
    stored = {("NCT00000002", "2026-10-17"), ("NCT00000003", "2026-10-17")}
    conn = ConnRecorder()
    inserted_documents = []

    def append_documents(df, *args, **kwargs):
        inserted_documents.extend(df.to_dict("records"))
        stored.update(zip(df["nct_id"], df["trial_version"]))

    monkeypatch.setattr(ct, "get_trials_from_api", lambda *args, **kwargs: copy.deepcopy(fetched))
    monkeypatch.setattr(
        ct,
        "_stored_versions_for_ids",
        lambda db_conn, ids: {key for key in stored if key[0] in ids},
    )
    monkeypatch.setattr(ct, "append_df_to_sql", append_documents)
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", lambda *args: None)
    monkeypatch.setattr(ct, "_mark_trials_checked", lambda *args: None)

    stats = ct.load_trials_to_db(
        conn, ["NCT00000001", "NCT00000002", "NCT00000003"], only_missing=False
    )

    assert stats == {"new_trials": 1, "new_versions": 1, "unchanged_versions": 1}
    assert {row["nct_id"] for row in inserted_documents} == {"NCT00000001", "NCT00000002"}
    assert conn.transaction_count == 1
    condition_rows = [
        row
        for copy_result in conn.copies
        if "COPY trial_condition " in copy_result.sql
        for row in copy_result.rows
    ]
    extracted_rows = [row for row in condition_rows if row[3] == "extracted"]
    assert extracted_rows == [
        ("NCT00000001", "2026-10-18", "Solid Tumor", "extracted", None),
        ("NCT00000002", "2026-10-18", "Solid Tumor", "extracted", None),
    ]
    assert (
        "NCT00000002",
        "2026-10-18",
        "KRAS p.G12C Mutant Advanced Solid Tumors",
        "reported",
        None,
    ) in condition_rows
    assert all(row[0] != "NCT00000003" for row in condition_rows)
