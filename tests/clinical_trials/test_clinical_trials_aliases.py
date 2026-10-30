from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import document_tools.clients.clinical_trials as ct

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial() -> dict:
    return json.loads((DATA / "clinicaltrials_NCT05919264.json").read_text())


class QueryResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class AliasConnection:
    def __init__(self, aliases=None, trial_rows=None):
        self.aliases = aliases or {}
        self.trial_rows = trial_rows or {}
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if f"FROM {ct.TRIAL_ALIAS_TABLE_NAME}" in sql and "SELECT alias_nct_id" in sql:
            return QueryResult(
                [
                    {"alias_nct_id": alias, "canonical_nct_id": canonical}
                    for alias, canonical in self.aliases.items()
                    if alias in params
                ]
            )
        if f"FROM {ct.TRIAL_TABLE_NAME}" in sql and "SELECT DISTINCT ON" in sql:
            ids = set(params[:-1] if "trial_version <= %s" in sql else params)
            return QueryResult(
                [self.trial_rows[nct_id] for nct_id in ids if nct_id in self.trial_rows]
            )
        return QueryResult([])


class ExecuteRecorder:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return QueryResult([])


def test_resolve_trial_ids_maps_aliases_and_preserves_canonical_ids():
    conn = AliasConnection({"NCT99999999": "NCT05919264"})
    assert ct._resolve_trial_ids(conn, ["nct99999999", "nct05267626"]) == {
        "NCT99999999": "NCT05919264",
        "NCT05267626": "NCT05267626",
    }


def test_get_trial_documents_from_db_masks_canonical_id_behind_requested_alias():
    trial = _trial()
    canonical_id = trial["protocolSection"]["identificationModule"]["nctId"]
    alias = "NCT99999999"
    conn = AliasConnection(
        {alias: canonical_id},
        {
            canonical_id: {
                "nct_id": canonical_id,
                "trial_version": "2026-08-17",
                "text": "trial text",
                "json_data": trial,
                "last_updated_at": "2026-08-17",
            }
        },
    )
    result = ct.get_trial_documents_from_db(conn, [alias])
    assert result.iloc[0]["nct_id"] == alias
    identification = result.iloc[0]["json_data"]["protocolSection"]["identificationModule"]
    assert identification["nctId"] == alias
    assert identification["nctIdAliases"][0] == canonical_id


def test_get_trial_documents_from_db_masks_alias_with_cutoff_date():
    canonical_id = "NCT05919264"
    alias = "NCT99999999"
    conn = AliasConnection(
        {alias: canonical_id},
        {
            canonical_id: {
                "nct_id": canonical_id,
                "trial_version": "2024-08-09",
                "text": "historical trial text",
                "json_data": None,
                "last_updated_at": "2024-08-09",
            }
        },
    )
    result = ct.get_trial_documents_from_db(conn, [alias], cutoff_date="2025-04-11")
    assert result.iloc[0]["nct_id"] == alias
    assert result.iloc[0]["trial_version"] == "2024-08-09"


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


def test_load_trials_to_db_stores_alias_response_under_canonical_id(monkeypatch):
    trial = _trial()
    canonical_id = trial["protocolSection"]["identificationModule"]["nctId"]
    alias = "NCT99999999"

    # Simulate get_trial() returning a canonical record under the requested alias.
    trial["protocolSection"]["identificationModule"]["nctIdAliases"] = [canonical_id, alias]
    trial["protocolSection"]["identificationModule"]["nctId"] = alias

    calls = SimpleNamespace(aliases=[], upserts=[], checked=[])

    # Require a refresh for the alias without querying the database.
    monkeypatch.setattr(
        ct, "_get_trials_needing_refresh", lambda conn, ids, expiry_days=None: {alias}
    )

    # Return the simulated alias response without making an HTTP request.
    # Copy it because the loader modifies the fetched record.
    monkeypatch.setattr(
        ct, "get_trials_from_api", lambda ids, progress_bar=True: [copy.deepcopy(trial)]
    )

    # Capture the alias-to-canonical mapping instead of writing it to the database.
    monkeypatch.setattr(
        ct, "upsert_trial_aliases", lambda conn, aliases: calls.aliases.append(dict(aliases))
    )

    # The default loader checks for existing version keys before inserting.
    monkeypatch.setattr(
        ct,
        "_stored_versions_for_ids",
        lambda conn, ids: {(canonical_id, "2026-08-17")} if calls.upserts else set(),
    )

    # Capture the document rows to verify they are stored under the canonical ID.
    monkeypatch.setattr(
        ct, "batch_upsert_trial_documents", lambda conn, df: calls.upserts.append(df.copy())
    )

    # Skip historical JSON cleanup; this test focuses on alias handling.
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", lambda conn, ids: None)

    # Capture which IDs are marked checked to verify canonical IDs are used.
    monkeypatch.setattr(
        ct, "_mark_trials_checked", lambda conn, ids: calls.checked.append(list(ids))
    )

    # Simulate successful storage by returning every requested ID.
    # Accept progress_bar because the loader passes it during verification.
    monkeypatch.setattr(
        ct,
        "get_trial_documents_from_db",
        lambda conn, ids, cutoff_date=None, progress_bar=True: pd.DataFrame({"nct_id": list(ids)}),
    )

    ct.load_trials_to_db(object(), [alias])

    assert calls.aliases == [{alias: canonical_id}]
    assert calls.upserts[0].iloc[0]["nct_id"] == canonical_id
    assert calls.checked == [[canonical_id]]
