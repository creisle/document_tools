"""Exercise pagination, resumability, concurrent changes, and CLI cleanup."""

import importlib.util
import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

# Load the one-off script by path; it is not an installed package module.
SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "backfill_pubdate_search.py"
SCRIPT_SPEC = importlib.util.spec_from_file_location("backfill_pubdate_search", SCRIPT_PATH)
assert SCRIPT_SPEC is not None and SCRIPT_SPEC.loader is not None
m = importlib.util.module_from_spec(SCRIPT_SPEC)
SCRIPT_SPEC.loader.exec_module(m)


class MetadataConnection:
    """Small stateful DB double; verify PostgreSQL query guards separately below."""

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.queries = []
        self.updates = []
        self.commits = 0
        self.rowcount = 0
        self.before_update = None

    def execute(self, sql, params):
        self.queries.append((sql, params))
        if "WHERE pmid = %s" in sql:
            pmid, excluded_id = params
            matches = [
                row for row in self.rows if row.get("pmid") == pmid and row["id"] != excluded_id
            ]
            return Mock(fetchone=Mock(return_value=dict(matches[0]) if matches else None))
        last_id, limit = params
        rows = sorted(
            (
                row
                for row in self.rows
                if row["id"] > last_id
                and ("AND pubdate_search IS NULL" not in sql or row.get("pubdate_search") is None)
            ),
            key=lambda row: row["id"],
        )
        return Mock(fetchall=Mock(return_value=[dict(row) for row in rows[:limit]]))

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def executemany(self, sql, changes):
        if self.before_update:
            self.before_update(self)
        self.updates.append((sql, list(changes)))
        self.rowcount = 0
        for (
            new_pmid,
            new_raw,
            new_epub,
            normalized,
            row_id,
            pmid,
            pmcid,
            doi,
            raw,
            epub,
            previous,
        ) in changes:
            for row in self.rows:
                if (
                    row["id"] == row_id
                    and row.get("pmid") == pmid
                    and row.get("pmcid") == pmcid
                    and row.get("doi") == doi
                    and row.get("pubdate") == raw
                    and row.get("epubdate") == epub
                    and row.get("pubdate_search") == previous
                ):
                    row["pmid"] = new_pmid
                    row["pubdate"] = new_raw
                    row["epubdate"] = new_epub
                    row["pubdate_search"] = normalized
                    self.rowcount += 1

    def commit(self):
        self.commits += 1


def refresh_raw_date(conn):
    conn.rows[0]["pubdate"] = "2021"


def refresh_search_date(conn):
    conn.rows[0]["pubdate_search"] = date(2022, 1, 1)


@pytest.mark.parametrize("batch_size", [1, 2, 3, 10])
def test_backfill_visits_all_batches_and_preserves_source_fields(batch_size):
    rows = [{"id": i, "pubdate": "2020 Feb", "last_updated_at": "unchanged"} for i in range(1, 8)]
    conn = MetadataConnection(rows)
    assert m.backfill_pubdate_search(conn, batch_size) == 7
    assert conn.commits == (7 + batch_size - 1) // batch_size
    assert all(row["pubdate_search"] == date(2020, 2, 1) for row in conn.rows)
    assert all(
        row["pubdate"] == "2020 Feb" and row["last_updated_at"] == "unchanged" for row in conn.rows
    )
    assert all("ORDER BY id LIMIT %s" in sql for sql, _ in conn.queries)
    assert all("id > %s" in sql for sql, _ in conn.queries)
    assert all("pubdate_search IS NULL" in sql for sql, _ in conn.queries)
    assert all("pubdate IS NOT DISTINCT FROM %s" in sql for sql, _ in conn.updates)
    assert all("last_updated_at" not in sql for sql, _ in conn.updates)


def test_backfill_handles_empty_database():
    conn = MetadataConnection([])
    assert m.backfill_pubdate_search(conn) == 0
    assert not conn.updates
    assert conn.commits == 0


def test_backfill_skips_already_populated_dates():
    conn = MetadataConnection([{"id": 1, "pubdate": "2020", "pubdate_search": date(2010, 1, 1)}])
    assert m.backfill_pubdate_search(conn) == 0
    assert conn.rows[0]["pubdate_search"] == date(2010, 1, 1)


def test_unusable_dates_do_not_stall_pagination(caplog):
    conn = MetadataConnection(
        [
            {"id": 1, "pubdate": "invalid"},
            {"id": 2, "pubdate": None},
            {"id": 3, "pubdate": "2020"},
            {"id": 4, "pubdate": "2020 Feb 30"},
        ]
    )
    assert m.backfill_pubdate_search(conn, 1) == 1
    assert len(conn.queries) == 5
    assert [params[0] for _, params in conn.queries] == [0, 1, 2, 3, 4]
    assert conn.rows[2]["pubdate_search"] == date(2020, 1, 1)
    assert "Cannot normalize" in caplog.text


def test_repeat_run_is_idempotent_even_with_unparseable_rows():
    conn = MetadataConnection([{"id": 5, "pubdate": "bad"}, {"id": 100, "pubdate": "2020"}])
    assert m.backfill_pubdate_search(conn, 1) == 1
    assert m.backfill_pubdate_search(conn, 1) == 0
    assert conn.rows[1]["pubdate_search"] == date(2020, 1, 1)


def test_repeated_raw_dates_are_normalized_once(monkeypatch):
    conn = MetadataConnection([{"id": i, "pubdate": "2020 Spring"} for i in range(1, 8)])
    normalizer = Mock(wraps=m.normalize_publication_dates)
    monkeypatch.setattr(m, "normalize_publication_dates", normalizer)
    assert m.backfill_pubdate_search(conn, 1) == 7
    normalizer.assert_called_once_with("2020 Spring", None)


@pytest.mark.parametrize("change", [refresh_raw_date, refresh_search_date])
def test_backfill_does_not_overwrite_concurrent_refresh(change):
    conn = MetadataConnection([{"id": 1, "pubdate": "2020"}])
    conn.before_update = change
    assert m.backfill_pubdate_search(conn) == 0
    if change is refresh_search_date:
        assert conn.rows[0]["pubdate_search"] == date(2022, 1, 1)
    else:
        assert conn.rows[0]["pubdate"] == "2021"
        assert conn.rows[0].get("pubdate_search") is None


@pytest.mark.parametrize("batch_size", [0, -1, -100])
def test_invalid_batch_size_fails_before_query(batch_size):
    conn = MetadataConnection([])
    with pytest.raises(ValueError, match="positive"):
        m.backfill_pubdate_search(conn, batch_size)
    assert not conn.queries


def test_keyset_handles_sparse_large_ids():
    conn = MetadataConnection(
        [{"id": 2**40, "pubdate": "2020"}, {"id": 2**40 + 100, "pubdate": "2021"}]
    )
    assert m.backfill_pubdate_search(conn, 1) == 2
    assert conn.queries[-1][1][0] == 2**40 + 100


@pytest.mark.parametrize("failure", [None, "schema", "backfill"])
def test_cli_uses_normal_connection_and_closes_it(monkeypatch, failure):
    conn = Mock()
    connect = Mock(return_value=conn)
    schema = Mock()
    backfill = Mock(return_value=2)
    monkeypatch.setattr(m, "connect", connect)
    monkeypatch.setattr(m, "create_db_table", schema)
    monkeypatch.setattr(m, "backfill_pubdate_search", backfill)
    monkeypatch.setattr("sys.argv", ["backfill_pubdate_search", "--batch-size", "2"])
    if failure:
        {"schema": schema, "backfill": backfill}[failure].side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            m.main()
        conn.rollback.assert_called_once()
    else:
        m.main()
        schema.assert_called_once_with(conn)
        backfill.assert_called_once_with(conn, 2, recompute=False, refetch=False, start_id=0)
        conn.rollback.assert_not_called()
    connect.assert_called_once_with()
    conn.close.assert_called_once()


@pytest.mark.parametrize("batch_size", ["0", "-1"])
def test_cli_rejects_invalid_batch_size_before_connection(monkeypatch, batch_size):
    connect = Mock()
    monkeypatch.setattr(m, "connect", connect)
    monkeypatch.setattr("sys.argv", ["backfill_pubdate_search", "--batch-size", batch_size])
    with pytest.raises(SystemExit):
        m.main()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "raw,old,expected",
    [
        ("2020", date(2020, 12, 31), date(2020, 1, 1)),
        ("2020 Feb", date(2020, 2, 29), date(2020, 2, 1)),
        ("2020 Jan-Mar", date(2020, 3, 31), date(2020, 1, 1)),
        ("2020 Summer", date(2020, 12, 31), date(2020, 7, 1)),
        ("2020 Feb 3", date(2020, 2, 3), date(2020, 2, 3)),
        ("invalid", date(2020, 1, 1), None),
    ],
)
def test_recompute_replaces_previously_stored_dates(raw, old, expected):
    conn = MetadataConnection([{"id": 1, "pubdate": raw, "pubdate_search": old}])
    assert m.backfill_pubdate_search(conn, recompute=True) == int(old != expected)
    assert conn.rows[0]["pubdate_search"] == expected
    assert m.backfill_pubdate_search(conn, recompute=True) == 0


@pytest.mark.parametrize("change", [refresh_raw_date, refresh_search_date])
def test_recompute_keeps_concurrent_changes(change):
    conn = MetadataConnection([{"id": 1, "pubdate": "2020", "pubdate_search": date(2020, 12, 31)}])
    conn.before_update = change
    assert m.backfill_pubdate_search(conn, recompute=True) == 0


def test_cli_recompute_flag_is_forwarded(monkeypatch):
    conn = Mock()
    backfill = Mock()
    monkeypatch.setattr(m, "connect", Mock(return_value=conn))
    monkeypatch.setattr(m, "create_db_table", Mock())
    monkeypatch.setattr(m, "backfill_pubdate_search", backfill)
    monkeypatch.setattr("sys.argv", ["backfill_pubdate_search", "--recompute"])
    m.main()
    backfill.assert_called_once_with(conn, 1000, recompute=True, refetch=False, start_id=0)


def api_metadata(pmid, pubdate="2020", epubdate=None, pmcid=None):
    """Create a minimal ESummary article including optional date/ID metadata."""
    ids = [{"idtype": "pubmed", "value": pmid}]
    if pmcid:
        ids.append({"idtype": "pmc", "value": pmcid})
    result = {
        "uid": pmid,
        "pubdate": pubdate,
        "pubtype": ["Journal Article"],
        "source": "Journal",
        "title": f"Article {pmid}",
        "articleids": ids,
    }
    if epubdate is not None:
        result["epubdate"] = epubdate
    return result


@pytest.mark.parametrize(
    "raw,electronic,expected",
    [
        ("2020", "2017 Dec 19", date(2017, 12, 19)),
        ("2020", "2026 Oct 15", date(2020, 1, 1)),
        ("2020 Feb", None, date(2020, 2, 1)),
        ("2020 Feb 30", "2019", date(2019, 1, 1)),
    ],
)
def test_refetch_recovers_both_dates_for_populated_rows(monkeypatch, raw, electronic, expected):
    conn = MetadataConnection(
        [{"id": 1, "pmid": "123", "pubdate": "2020", "pubdate_search": date(2020, 12, 31)}]
    )
    fetch = Mock(return_value=[api_metadata("123", raw, electronic)])
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    fetch.assert_called_once_with(["123"], raise_on_error=True, force_refresh=True)
    assert conn.rows[0]["pubdate_search"] == expected
    assert conn.rows[0]["pubdate"] == raw
    assert conn.rows[0]["epubdate"] == electronic
    assert "last_updated_at = CURRENT_TIMESTAMP" in conn.updates[0][0]


def test_recompute_uses_stored_electronic_date_without_network(monkeypatch):
    conn = MetadataConnection(
        [
            {
                "id": 1,
                "pmid": "123",
                "pubdate": "2020",
                "epubdate": "2017 Dec 19",
                "pubdate_search": date(2020, 1, 1),
            }
        ]
    )
    fetch = Mock()
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, recompute=True) == 1
    assert conn.rows[0]["pubdate_search"] == date(2017, 12, 19)
    fetch.assert_not_called()


def test_refetch_missing_article_fails_without_writing_batch(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "123", "pubdate": "2020"}])
    monkeypatch.setattr(m, "get_pubmed_metadata", Mock(return_value=[]))
    with pytest.raises(ValueError, match="123"):
        m.backfill_pubdate_search(conn, refetch=True)
    assert not conn.updates
    assert conn.commits == 0
    assert conn.rows[0]["pubdate"] == "2020"


def test_refetch_http_failure_does_not_commit_or_clear_existing_dates(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "123", "pubdate": "2020"}])
    monkeypatch.setattr(m, "get_pubmed_metadata", Mock(side_effect=RuntimeError("API failed")))
    with pytest.raises(RuntimeError, match="API failed"):
        m.backfill_pubdate_search(conn, refetch=True)
    assert not conn.updates
    assert conn.commits == 0


def test_refetch_pmc_alias_preserves_original_database_key(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "PMC123", "pubdate": "2020"}])
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[api_metadata("456", "2020", "2019", "PMC123")])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    assert conn.rows[0]["pmid"] == "PMC123"
    assert conn.rows[0]["pubdate_search"] == date(2019, 1, 1)


def test_start_id_resumes_after_committed_batch(monkeypatch):
    conn = MetadataConnection([{"id": i, "pmid": str(i), "pubdate": "2020"} for i in range(1, 5)])
    fetch = Mock(
        return_value=[api_metadata("3", "2020", "2019"), api_metadata("4", "2020", "2019")]
    )
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True, start_id=2) == 2
    fetch.assert_called_once_with(["3", "4"], raise_on_error=True, force_refresh=True)
    assert conn.rows[0].get("pubdate_search") is None
    assert conn.rows[1].get("pubdate_search") is None


def test_negative_start_id_fails_before_query():
    conn = MetadataConnection([])
    with pytest.raises(ValueError, match="nonnegative"):
        m.backfill_pubdate_search(conn, start_id=-1)
    assert not conn.queries


def test_cli_refetch_and_resume_flags_are_forwarded(monkeypatch):
    conn = Mock()
    backfill = Mock()
    monkeypatch.setattr(m, "connect", Mock(return_value=conn))
    monkeypatch.setattr(m, "create_db_table", Mock())
    monkeypatch.setattr(m, "backfill_pubdate_search", backfill)
    monkeypatch.setattr("sys.argv", ["backfill_pubdate_search", "--refetch", "--start-id", "123"])
    m.main()
    backfill.assert_called_once_with(conn, 1000, recompute=False, refetch=True, start_id=123)


def refresh_electronic_date(conn):
    conn.rows[0]["epubdate"] = "2018"


def test_refetch_keeps_concurrent_electronic_date_change(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "123", "pubdate": "2020", "epubdate": None}])
    conn.before_update = refresh_electronic_date
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[api_metadata("123", "2020", "2017")])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 0
    assert conn.rows[0]["epubdate"] == "2018"


def test_refetch_electronic_only_article(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "123", "pubdate": None}])
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[api_metadata("123", None, "2017 Dec 19")])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    assert conn.rows[0]["pubdate_search"] == date(2017, 12, 19)


@pytest.mark.parametrize("pmid", ["", None, "   "])
@pytest.mark.parametrize("pmcid", ["", None, "   "])
def test_refetch_missing_both_identifiers_raises_before_network_or_writes(monkeypatch, pmid, pmcid):
    original = {
        "id": 6001,
        "pmid": pmid,
        "pmcid": pmcid,
        "pubdate": "2020",
        "epubdate": "2019",
        "pubdate_search": date(2019, 1, 1),
    }
    conn = MetadataConnection([original])
    fetch = Mock()
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    with pytest.raises(ValueError, match="Metadata ID 6001 has neither a PMID nor a PMCID"):
        m.backfill_pubdate_search(conn, refetch=True, start_id=6000)
    assert conn.rows == [original]
    assert not conn.updates
    assert conn.commits == 0
    fetch.assert_not_called()


def test_invalid_identifier_stops_mixed_batch_before_refetch_or_changes(monkeypatch):
    original = [
        {"id": 6001, "pmid": "123", "pubdate": "2020"},
        {"id": 6002, "pmid": "", "pmcid": "", "pubdate": "2020"},
        {"id": 6003, "pmid": "456", "pubdate": "2020"},
    ]
    conn = MetadataConnection(original)
    fetch = Mock()
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    with pytest.raises(ValueError, match="Metadata ID 6002"):
        m.backfill_pubdate_search(conn, refetch=True, start_id=6000)
    assert conn.rows == original
    assert not conn.updates
    assert conn.commits == 0
    fetch.assert_not_called()


@pytest.mark.parametrize("pmid", ["", None, "   "])
def test_refetch_uses_pmcid_when_pmid_is_missing(monkeypatch, pmid):
    conn = MetadataConnection([{"id": 6001, "pmid": pmid, "pmcid": "PMC123", "pubdate": "2020"}])
    fetch = Mock(return_value=[api_metadata("456", "2020", "2019", "PMC123")])
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True, start_id=6000) == 1
    fetch.assert_called_once_with(["PMC123"], raise_on_error=True, force_refresh=True)
    assert conn.rows[0]["pubdate_search"] == date(2019, 1, 1)
    assert conn.rows[0]["pmid"] == pmid
    assert "SELECT *" in conn.queries[0][0]


def pmc_only_metadata(pmcid, pubdate, epubdate):
    result = api_metadata(pmcid.removeprefix("PMC"), pubdate, epubdate)
    result["articleids"] = [{"idtype": "pmc", "value": pmcid}]
    return result


def test_refetch_retains_multiple_pmc_only_articles(monkeypatch):
    conn = MetadataConnection(
        [
            {"id": 1, "pmid": "", "pmcid": "PMC123", "pubdate": "2020"},
            {"id": 2, "pmid": "PMC456", "pmcid": "PMC456", "pubdate": "2020"},
        ]
    )
    fetch = Mock(
        return_value=[
            pmc_only_metadata("PMC123", "2020", "2019"),
            pmc_only_metadata("PMC456", "2020", "2018"),
        ]
    )
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True) == 2
    fetch.assert_called_once_with(["PMC123", "PMC456"], raise_on_error=True, force_refresh=True)
    assert [row["pubdate_search"] for row in conn.rows] == [date(2019, 1, 1), date(2018, 1, 1)]


def test_refetch_prefers_available_pmid_over_pmcid(monkeypatch):
    conn = MetadataConnection([{"id": 1, "pmid": "123", "pmcid": "PMC123", "pubdate": "2020"}])
    fetch = Mock(return_value=[api_metadata("123", "2020", "2019", "PMC123")])
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    fetch.assert_called_once_with(["123"], raise_on_error=True, force_refresh=True)


def test_blank_pmid_is_routed_through_existing_pmc_client(monkeypatch):
    conn = MetadataConnection([{"id": 6001, "pmid": "", "pmcid": "PMC123", "pubdate": "2020"}])
    backend = Mock(side_effect=[[], [pmc_only_metadata("PMC123", "2020", "2019")]])
    monkeypatch.setattr("document_tools.clients.pubmed_metadata._get_pubmed_metadata", backend)
    assert m.backfill_pubdate_search(conn, refetch=True, start_id=6000) == 1
    assert backend.call_args_list[0].args == ([],)
    assert backend.call_args_list[0].kwargs["database"] == "pubmed"
    assert backend.call_args_list[1].args == (["123"],)
    assert backend.call_args_list[1].kwargs["database"] == "pmc"
    assert backend.call_args_list[1].kwargs["force_refresh"] is True
    assert conn.rows[0]["pubdate_search"] == date(2019, 1, 1)


def unidentified_doi_row(**updates):
    row = {
        "id": 6240,
        "pmid": "",
        "pmcid": "",
        "doi": "10.1172/jci38379",
        "pubdate": "2010 Feb",
        "epubdate": None,
        "pubdate_search": None,
        "title": "Brachyury promotes epithelial-mesenchymal transition",
    }
    row.update(updates)
    return row


def test_refetch_recovers_and_persists_pmid_from_doi(monkeypatch):
    conn = MetadataConnection([unidentified_doi_row()])
    resolve = Mock(return_value=["20071775"])
    fetch = Mock(return_value=[api_metadata("20071775", "2010 Feb", "2010 Jan 19")])
    monkeypatch.setattr(m, "doi_to_pmids", resolve)
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    assert m.backfill_pubdate_search(conn, refetch=True, start_id=6000) == 1
    resolve.assert_called_once_with(
        "10.1172/jci38379", conn, force_refresh=True, cache_results=False
    )
    fetch.assert_called_once_with(["20071775"], raise_on_error=True, force_refresh=True)
    assert conn.rows[0]["pmid"] == "20071775"
    assert conn.rows[0]["pubdate_search"] == date(2010, 1, 19)
    assert conn.rows[0]["title"] == unidentified_doi_row()["title"]
    assert "SELECT *" in conn.queries[0][0]
    assert conn.commits == 1


@pytest.mark.parametrize("matches", [[], ["20071775", "999"]])
def test_doi_recovery_rejects_zero_or_multiple_matches(monkeypatch, matches):
    original = unidentified_doi_row()
    conn = MetadataConnection([original])
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=matches))
    fetch = Mock()
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    with pytest.raises(ValueError, match="expected exactly one") as error:
        m.backfill_pubdate_search(conn, refetch=True)
    assert repr(original) in str(error.value)
    assert conn.rows == [original]
    assert not conn.updates and conn.commits == 0
    fetch.assert_not_called()


def test_doi_recovery_rejects_existing_pmid_owner(monkeypatch):
    original = unidentified_doi_row()
    existing = {"id": 500, "pmid": "20071775", "doi": original["doi"], "pubdate": "2010"}
    conn = MetadataConnection([existing, original])
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=["20071775"]))
    with pytest.raises(ValueError, match="already belongs to another") as error:
        m.backfill_pubdate_search(conn, refetch=True, start_id=6000)
    assert repr(original) in str(error.value)
    assert "'id': 500" in str(error.value)
    assert conn.rows == [existing, original]
    assert not conn.updates and conn.commits == 0


def test_doi_recovery_rejects_same_pmid_for_two_rows_in_batch(monkeypatch):
    rows = [unidentified_doi_row(), unidentified_doi_row(id=6241, doi="10.1000/other")]
    conn = MetadataConnection(rows)
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=["20071775"]))
    with pytest.raises(ValueError, match="already belongs to another"):
        m.backfill_pubdate_search(conn, refetch=True)
    assert conn.rows == rows
    assert not conn.updates


@pytest.mark.parametrize("doi", ["", None, "not a doi"])
def test_unrecoverable_row_error_includes_full_record(monkeypatch, doi):
    row = unidentified_doi_row(doi=doi)
    conn = MetadataConnection([row])
    resolve = Mock()
    monkeypatch.setattr(m, "doi_to_pmids", resolve)
    with pytest.raises(ValueError) as error:
        m.backfill_pubdate_search(conn, refetch=True)
    assert repr(row) in str(error.value)
    resolve.assert_not_called()


def test_doi_resolution_does_not_run_when_pmcid_is_available(monkeypatch):
    row = unidentified_doi_row(pmcid="PMC123")
    conn = MetadataConnection([row])
    resolve = Mock()
    monkeypatch.setattr(m, "doi_to_pmids", resolve)
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[pmc_only_metadata("PMC123", "2010", None)])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    resolve.assert_not_called()


def test_failed_date_fetch_does_not_persist_recovered_pmid(monkeypatch):
    original = unidentified_doi_row()
    conn = MetadataConnection([original])
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=["20071775"]))
    monkeypatch.setattr(m, "get_pubmed_metadata", Mock(side_effect=RuntimeError("API failed")))
    with pytest.raises(RuntimeError, match="API failed"):
        m.backfill_pubdate_search(conn, refetch=True)
    assert conn.rows == [original]
    assert not conn.updates and conn.commits == 0


def change_recovery_doi(conn):
    conn.rows[0]["doi"] = "10.1000/changed"


def test_doi_recovery_preserves_concurrent_identifier_change(monkeypatch):
    conn = MetadataConnection([unidentified_doi_row()])
    conn.before_update = change_recovery_doi
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=["20071775"]))
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[api_metadata("20071775", "2010", None)])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 0
    assert conn.rows[0]["doi"] == "10.1000/changed"
    assert conn.rows[0]["pmid"] == ""


def test_recovered_pmid_is_persisted_even_if_dates_are_unchanged(monkeypatch):
    conn = MetadataConnection(
        [unidentified_doi_row(pubdate="2010", epubdate="2009", pubdate_search=date(2009, 1, 1))]
    )
    monkeypatch.setattr(m, "doi_to_pmids", Mock(return_value=["20071775"]))
    monkeypatch.setattr(
        m, "get_pubmed_metadata", Mock(return_value=[api_metadata("20071775", "2010", "2009")])
    )
    assert m.backfill_pubdate_search(conn, refetch=True) == 1
    assert conn.rows[0]["pmid"] == "20071775"


def test_refetch_matches_mixed_pmc_aliases_without_requiring_pmids(monkeypatch):
    payload = json.loads(
        (
            Path(__file__).parent.parent / "data" / "api" / "pmc_esummary_identifier_aliases.json"
        ).read_text()
    )["result"]
    raw = [api_metadata("999", "2020", "2019", "PMC999")]
    raw.extend(payload[uid] for uid in payload["uids"])
    fetch = Mock(return_value=raw)
    monkeypatch.setattr(m, "get_pubmed_metadata", fetch)
    rows = [
        {"id": 1, "pmid": "999", "pmcid": "PMC999"},
        {"id": 2, "pmid": "PMC10639721", "pmcid": "PMC10639721"},
        {"id": 3, "pmid": "", "pmcid": "PMC1180821"},
        {"id": 4, "pmid": "PMC133745", "pmcid": "PMC133745"},
    ]
    result = m.refetch_publication_dates(rows)
    assert set(result) == {"999", "PMC10639721", "PMC1180821", "PMC133745"}
    assert result["PMC10639721"] == ("2023 Nov", "2023 Nov 10")
    assert result["PMC1180821"] == ("2005 Jul 19", "2005 Jul 19")
    fetch.assert_called_once_with(
        ["999", "PMC10639721", "PMC1180821", "PMC133745"], raise_on_error=True, force_refresh=True
    )
