"""Incremental ClinicalTrials.gov sync: fully offline tests."""

import copy
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

import document_tools.clients.clinical_trials as ct

NORMALIZE_AFTER_SYNC = ct._normalize_trial_conditions_after_sync


@pytest.fixture(autouse=True)
def disable_automatic_trial_condition_normalization(monkeypatch):
    """Keep sync tests independent of optional local normalization resources."""
    monkeypatch.setattr(ct, "_normalize_trial_conditions_after_sync", lambda conn: None)


class FakeConn:
    def __init__(self, existing=(), today=date(2026, 10, 18)):
        self.existing = set(existing)
        self.today = today
        self.checked = []
        self.closed = False
        self.lock_events = []

    def execute(self, sql, params=None):
        if sql in {"SELECT pg_advisory_lock(%s)", "SELECT pg_advisory_unlock(%s)"}:
            assert params == [ct.TRIAL_SYNC_LOCK_KEY]
            self.lock_events.append("unlock" if "unlock" in sql else "lock")
            return None
        if "SELECT CURRENT_DATE" in sql:
            return SimpleNamespace(fetchone=lambda: {"current_date": self.today})
        if "SELECT nct_id, trial_version" in sql:
            ids = set(params[0])
            rows = [
                {"nct_id": nct_id, "trial_version": date.fromisoformat(version)}
                for nct_id, version in self.existing
                if nct_id in ids
            ]
            return SimpleNamespace(fetchall=lambda: rows)
        raise AssertionError(sql)

    def close(self):
        self.closed = True


def test_sync_fetches_all_changed_trials_and_advances_one_watermark(monkeypatch):
    conn = FakeConn()
    events = []
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-16")

    def get_changed(since, updated_through_date=None):
        events.append(("discovery", since, updated_through_date))
        return ["NCT00000002", "NCT00000001", "NCT00000002"]

    monkeypatch.setattr(ct, "get_trials_updated_since", get_changed)

    def load(_, ids, **kwargs):
        events.append(("load", ids, kwargs))
        return {"new_trials": 1, "new_versions": 1, "unchanged_versions": 0}

    monkeypatch.setattr(ct, "load_trials_to_db", load)
    monkeypatch.setattr(
        ct, "_normalize_trial_conditions_after_sync", lambda _: events.append(("normalize",))
    )
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda _, d: events.append(("advance", d)))
    assert ct.update_changed_trials_in_db(db_conn=conn) == 2
    assert events == [
        ("discovery", "2026-10-16", "2026-10-18"),
        (
            "load",
            ["NCT00000001", "NCT00000002"],
            {"chunk_size": 100, "only_missing": False, "force_refresh": True, "strict": True},
        ),
        ("normalize",),
        ("advance", "2026-10-18"),
    ]


def test_already_synchronized_does_not_normalize(monkeypatch):
    conn = FakeConn(today=date(2026, 10, 18))
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-18")
    monkeypatch.setattr(
        ct,
        "_normalize_trial_conditions_after_sync",
        lambda _: pytest.fail("should not normalize when no sync ran"),
    )

    assert ct.update_changed_trials_in_db(db_conn=conn) == 0


def test_full_refresh_normalizes_once_before_advancing_watermark(monkeypatch):
    conn = FakeConn(existing={("NCT00000001", "2026-10-17")})
    events = []
    monkeypatch.setattr(ct, "_get_stored_trial_ids", lambda _: ["NCT00000001"])
    monkeypatch.setattr(ct, "load_trials_to_db", lambda *args, **kwargs: events.append(("load",)))
    monkeypatch.setattr(
        ct, "_normalize_trial_conditions_after_sync", lambda _: events.append(("normalize",))
    )
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda _, d: events.append(("advance", d)))

    assert ct.update_all_trials_in_db(db_conn=conn) == 1
    assert events == [("load",), ("normalize",), ("advance", "2026-10-18")]


def test_full_refresh_explicitly_overwrites_existing_versions(monkeypatch):
    conn = FakeConn(existing={("NCT00000001", "2026-10-17")})
    calls = []
    monkeypatch.setattr(ct, "_get_stored_trial_ids", lambda _: ["NCT00000001"])
    monkeypatch.setattr(ct, "load_trials_to_db", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *args: None)

    assert ct.update_all_trials_in_db(db_conn=conn) == 1
    assert calls == [
        {
            "chunk_size": 100,
            "only_missing": False,
            "force_refresh": True,
            "strict": True,
            "skip_existing_versions": False,
        }
    ]


def test_sync_failure_does_not_advance_watermark(monkeypatch):
    conn = FakeConn()
    calls = []
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-15")
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: ["NCT00000001"])
    monkeypatch.setattr(
        ct, "load_trials_to_db", lambda *a, **kw: (_ for _ in ()).throw(OSError("API down"))
    )
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *_: calls.append("advanced"))
    with pytest.raises(IOError, match="API down"):
        ct.update_changed_trials_in_db(db_conn=conn)
    assert not calls


def test_dry_run_lists_new_and_existing_ids_without_writing(monkeypatch, capsys):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: ["NCT1", "NCT2"])
    monkeypatch.setattr(ct, "load_trials_to_db", lambda *a, **kw: pytest.fail("should not load"))
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *a: pytest.fail("should not advance"))
    assert ct.update_changed_trials_in_db(db_conn=conn, dry_run=True) == 2
    assert capsys.readouterr().out == "NCT1\nNCT2\n"


def test_override_may_replay_but_cannot_skip_dates(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-16")
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: [])
    assert ct.update_changed_trials_in_db(db_conn=conn, since_date="2026-10-15", dry_run=True) == 0
    with pytest.raises(ValueError, match="later than"):
        ct.update_changed_trials_in_db(db_conn=conn, since_date="2026-10-17", dry_run=True)


def _trial(nct_id, version):
    path = Path(__file__).parent.parent / "data" / "api" / "clinicaltrials_NCT05919264.json"
    data = json.loads(path.read_text())
    protocol = data["protocolSection"]
    protocol["identificationModule"]["nctId"] = nct_id
    protocol["statusModule"]["lastUpdatePostDateStruct"] = {"date": version}
    return data


def test_incremental_ingestion_only_writes_new_trial_versions(monkeypatch):
    existing = {("NCT00000001", "2026-10-17"), ("NCT00000002", "2026-10-16")}
    conn = FakeConn(existing=existing)
    fetched = [
        _trial("NCT00000001", "2026-10-17"),  # unchanged
        _trial("NCT00000002", "2026-10-18"),  # new version
        _trial("NCT00000003", "2026-10-18"),  # entirely new trial
    ]
    upserts = []
    cleanups = []
    checked = []
    monkeypatch.setattr(ct, "get_trials_from_api", lambda *args, **kwargs: copy.deepcopy(fetched))

    def record_upserts(c, df):
        records = df.to_dict("records")
        upserts.extend(records)
        c.existing.update((row["nct_id"], row["trial_version"]) for row in records)

    monkeypatch.setattr(ct, "batch_upsert_trial_documents", record_upserts)
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", lambda c, ids: cleanups.extend(ids))
    monkeypatch.setattr(ct, "_mark_trials_checked", lambda c, ids: checked.extend(ids))
    monkeypatch.setattr(
        ct,
        "get_trial_documents_from_db",
        lambda *args, **kwargs: pytest.fail("incremental verification must only read keys"),
    )
    stats = ct.load_trials_to_db(
        conn, ["NCT00000001", "NCT00000002", "NCT00000003"], only_missing=False, force_refresh=True
    )
    assert stats == {"new_trials": 1, "new_versions": 1, "unchanged_versions": 1}
    assert [row["nct_id"] for row in upserts] == ["NCT00000002", "NCT00000003"]
    assert cleanups == ["NCT00000002", "NCT00000003"]
    assert set(checked) == {"NCT00000001", "NCT00000002", "NCT00000003"}


def test_existing_version_does_not_regenerate_documents_or_mappings(monkeypatch):
    conn = FakeConn(existing={("NCT00000001", "2026-10-17")})
    monkeypatch.setattr(
        ct, "get_trials_from_api", lambda *args, **kwargs: [_trial("NCT00000001", "2026-10-17")]
    )
    monkeypatch.setattr(ct, "batch_upsert_trial_documents", lambda *args: pytest.fail("rewritten"))
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", lambda *args: pytest.fail("cleaned"))
    monkeypatch.setattr(ct, "_mark_trials_checked", lambda *args: None)
    monkeypatch.setattr(
        ct, "get_trial_documents_from_db", lambda *a, **k: pytest.fail("fetched document")
    )
    assert (
        ct.load_trials_to_db(conn, ["NCT00000001"], only_missing=False, force_refresh=True)[
            "unchanged_versions"
        ]
        == 1
    )


def test_explicit_full_refresh_overwrites_existing_trial_version(monkeypatch):
    conn = FakeConn(existing={("NCT00000001", "2026-10-17")})
    upserts = []
    trial = _trial("NCT00000001", "2026-10-17")
    monkeypatch.setattr(ct, "get_trials_from_api", lambda *a, **k: [trial])
    monkeypatch.setattr(
        ct, "batch_upsert_trial_documents", lambda c, df: upserts.extend(df.to_dict("records"))
    )
    monkeypatch.setattr(ct, "clear_nonlatest_trial_json", lambda *a: None)
    monkeypatch.setattr(ct, "_mark_trials_checked", lambda *a: None)
    import pandas as pd

    monkeypatch.setattr(
        ct, "get_trial_documents_from_db", lambda *a, **k: pd.DataFrame([{"nct_id": "NCT00000001"}])
    )

    result = ct.load_trials_to_db(
        conn, ["NCT00000001"], only_missing=False, force_refresh=True, skip_existing_versions=False
    )
    assert result is None
    assert [row["nct_id"] for row in upserts] == ["NCT00000001"]


def test_sync_keeps_watermark_if_discovery_fails(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(
        ct, "get_trials_updated_since", lambda *a, **kw: (_ for _ in ()).throw(OSError("network"))
    )
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *a: pytest.fail("must not advance"))
    with pytest.raises(OSError, match="network"):
        ct.update_changed_trials_in_db(db_conn=conn)


def test_sync_does_not_advance_if_not_strict(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: [])
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *a: pytest.fail("must not advance"))
    ct.update_changed_trials_in_db(db_conn=conn, strict=False)


def test_watermark_updates_are_monotonic():
    queries = []

    class RecordingConn:
        def execute(self, query, params=None):
            queries.append((query, params))

    ct.set_trial_sync_date(RecordingConn(), "2026-09-27")
    assert "GREATEST(" in queries[0][0]
    assert queries[0][1] == [ct.TRIAL_SYNC_SOURCE, "2026-09-27"]


def test_uninitialized_watermark_does_not_discover_or_modify(monkeypatch):
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: None)
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: pytest.fail("called"))
    with pytest.raises(RuntimeError, match="Hugging Face"):
        ct.update_changed_trials_in_db(db_conn=FakeConn())


@pytest.mark.parametrize("full_refresh", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_sync_holds_lock_until_load_and_watermark_finish(monkeypatch, full_refresh, fail):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "_get_stored_trial_ids", lambda _: ["NCT00000001"])
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: ["NCT00000001"])
    advanced = []

    def load(*args, **kwargs):
        assert conn.lock_events == ["lock"]
        if fail:
            raise RuntimeError("refresh failed")

    def advance(*args):
        assert conn.lock_events == ["lock"]
        advanced.append(True)

    monkeypatch.setattr(ct, "load_trials_to_db", load)
    monkeypatch.setattr(ct, "set_trial_sync_date", advance)
    update = ct.update_all_trials_in_db if full_refresh else ct.update_changed_trials_in_db
    if fail:
        with pytest.raises(RuntimeError, match="refresh failed"):
            update(db_conn=conn)
        assert advanced == []
    else:
        assert update(db_conn=conn) == 1
        assert advanced == [True]
    assert conn.lock_events == ["lock", "unlock"]
    assert not conn.closed  # Caller-owned connections remain usable.


def test_waiter_rechecks_watermark_and_skips_completed_sync(monkeypatch):
    conn = FakeConn()

    def watermark(_):
        assert conn.lock_events == ["lock"]
        return "2026-10-18"  # The preceding updater completed while this caller waited.

    monkeypatch.setattr(ct, "get_trial_sync_date", watermark)
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: pytest.fail("refetched"))
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *a: pytest.fail("rewritten"))
    assert ct.update_changed_trials_in_db(db_conn=conn) == 0
    assert conn.lock_events == ["lock", "unlock"]


def test_explicit_since_date_can_replay_current_watermark(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-18")
    calls = []
    monkeypatch.setattr(
        ct, "get_trials_updated_since", lambda since, **kw: calls.append(since) or []
    )
    monkeypatch.setattr(ct, "set_trial_sync_date", lambda *a: None)
    ct.update_changed_trials_in_db(db_conn=conn, since_date="2026-10-18")
    assert calls == ["2026-10-18"]
    assert conn.lock_events == ["lock", "unlock"]


def test_dry_run_does_not_acquire_sync_lock(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: "2026-10-17")
    monkeypatch.setattr(ct, "get_trials_updated_since", lambda *a, **kw: [])
    ct.update_changed_trials_in_db(db_conn=conn, dry_run=True)
    assert conn.lock_events == []


def test_owned_connection_is_released_and_closed_on_failure(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(ct, "connect", lambda **kw: conn)
    monkeypatch.setattr(ct, "get_trial_sync_date", lambda _: None)
    with pytest.raises(RuntimeError, match="not initialized"):
        ct.update_changed_trials_in_db()
    assert conn.lock_events == ["lock", "unlock"]
    assert conn.closed


def test_failed_lock_acquisition_does_not_unlock(monkeypatch):
    conn = FakeConn()

    def execute(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(conn, "execute", execute)
    monkeypatch.setattr(ct, "connect", lambda **kw: conn)
    with pytest.raises(RuntimeError, match="connection lost"):
        ct.update_changed_trials_in_db()
    assert conn.lock_events == []
    assert conn.closed


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_DSN"), reason="TEST_POSTGRES_DSN is not configured"
)
def test_postgres_sync_lock_survives_commit_and_releases_on_disconnect():
    # Use a dedicated test database: this deliberately takes the real sync lock.
    dsn = os.environ["TEST_POSTGRES_DSN"]
    with psycopg.connect(dsn, autocommit=True) as owner:
        with psycopg.connect(dsn, autocommit=True) as waiter:
            owner.execute("SELECT pg_advisory_lock(%s)", [ct.TRIAL_SYNC_LOCK_KEY])
            try:
                with owner.transaction():
                    owner.execute("SELECT 1")
                acquired = waiter.execute(
                    "SELECT pg_try_advisory_lock(%s)", [ct.TRIAL_SYNC_LOCK_KEY]
                ).fetchone()[0]
                if acquired:
                    waiter.execute("SELECT pg_advisory_unlock(%s)", [ct.TRIAL_SYNC_LOCK_KEY])
                assert not acquired
            finally:
                # No explicit unlock: PostgreSQL must release the session's lock.
                owner.close()
            acquired = waiter.execute(
                "SELECT pg_try_advisory_lock(%s)", [ct.TRIAL_SYNC_LOCK_KEY]
            ).fetchone()[0]
            try:
                assert acquired
            finally:
                if acquired:
                    waiter.execute("SELECT pg_advisory_unlock(%s)", [ct.TRIAL_SYNC_LOCK_KEY])


def test_sync_normalization_skips_when_mapper_dependencies_are_unavailable(monkeypatch):
    import document_tools.trial_condition_normalization as normalization

    monkeypatch.setattr(normalization, "trial_term_mapper_available", lambda: False)
    monkeypatch.setattr(
        normalization,
        "disease_index_exists",
        lambda: pytest.fail("index should not be checked without mapper dependencies"),
    )
    monkeypatch.setattr(
        normalization,
        "normalize_conditions",
        lambda conn: pytest.fail("normalization should be skipped"),
    )

    NORMALIZE_AFTER_SYNC(FakeConn())


def test_sync_normalization_warns_when_disease_index_is_missing(monkeypatch, caplog):
    import document_tools.trial_condition_normalization as normalization

    monkeypatch.setattr(normalization, "trial_term_mapper_available", lambda: True)
    monkeypatch.setattr(normalization, "disease_index_exists", lambda: False)
    monkeypatch.setattr(
        normalization,
        "normalize_conditions",
        lambda conn: pytest.fail("normalization should be skipped"),
    )

    NORMALIZE_AFTER_SYNC(FakeConn())

    assert "disease normalization index has not been built" in caplog.text
    assert "document-tools-trial-normalization --refresh-index" in caplog.text


def test_sync_normalization_runs_when_mapper_and_index_are_available(monkeypatch):
    import document_tools.trial_condition_normalization as normalization

    conn = FakeConn()
    calls = []
    monkeypatch.setattr(normalization, "trial_term_mapper_available", lambda: True)
    monkeypatch.setattr(normalization, "disease_index_exists", lambda: True)
    monkeypatch.setattr(
        normalization,
        "normalize_conditions",
        lambda db_conn: calls.append(db_conn) or {"conditions": 2, "mappings": 2},
    )

    NORMALIZE_AFTER_SYNC(conn)

    assert calls == [conn]
