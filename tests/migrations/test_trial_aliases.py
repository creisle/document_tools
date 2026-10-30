import document_tools.clients.clinical_trials as ct


class QueryResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class ExecuteRecorder:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return QueryResult([])


def test_upsert_trial_aliases_bulk_migrates_legacy_alias_rows_and_lookup():
    conn = ExecuteRecorder()
    ct.upsert_trial_aliases(conn, {"nct99999999": "nct05919264", "nct88888888": "nct05267626"})
    alias_ids = ["NCT99999999", "NCT88888888"]
    canonical_ids = ["NCT05919264", "NCT05267626"]
    assert len(conn.calls) == 8
    assert "UNNEST(%s::text[], %s::text[])" in conn.calls[0][0]
    assert conn.calls[0][1] == [alias_ids, canonical_ids]
    assert "INSERT INTO trial_document" in conn.calls[1][0]
    assert "UPDATE trial_document AS trial SET json_data" in conn.calls[2][0]
    assert "{protocolSection,identificationModule,nctId}" in conn.calls[2][0]
    assert "INSERT INTO trial_condition" in conn.calls[3][0]
    assert "INSERT INTO trial_drug" in conn.calls[4][0]
    assert "DELETE FROM trial_document AS trial USING trial_alias AS alias" in conn.calls[5][0]
    assert "INSERT INTO trial_lookup" in conn.calls[6][0]
    assert "DELETE FROM trial_lookup AS lookup USING trial_alias AS alias" in conn.calls[7][0]
