"""The one-off reset clears term and donor-link tables in one transaction."""

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "reset_trial_terms.py"
spec = importlib.util.spec_from_file_location("reset_trial_terms_test", SCRIPT)
assert spec and spec.loader
reset = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reset)


class FakeConnection:
    def __init__(self):
        self.queries = []
        self.in_transaction = False
        self.truncated_in_transaction = False
        self.closed = False

    def execute(self, sql):
        self.queries.append(sql)
        if sql.startswith("TRUNCATE"):
            self.truncated_in_transaction = self.in_transaction
        if sql.startswith("SELECT current_database"):
            return FakeResult({"name": "test_db"})
        return FakeResult({"conditions": 4, "drugs": 2, "fallbacks": 1})

    @contextmanager
    def transaction(self):
        self.in_transaction = True
        try:
            yield
        finally:
            self.in_transaction = False

    def close(self):
        self.closed = True


class FakeResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


def test_reset_requires_confirmation(monkeypatch):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    monkeypatch.setattr(reset, "connect", lambda: pytest.fail("database must not be opened"))
    with pytest.raises(SystemExit) as ex:
        reset.main()
    assert ex.value.code == 2


def test_reset_truncates_terms_and_fallback_links(monkeypatch, capsys):
    conn = FakeConnection()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--yes"])
    monkeypatch.setattr(reset, "connect", lambda: conn)
    reset.main()
    assert any(
        q == "TRUNCATE TABLE trial_condition, trial_drug, trial_term_fallback" for q in conn.queries
    )
    assert conn.truncated_in_transaction and conn.closed
    assert all("TRUNCATE TABLE trial_document" not in q for q in conn.queries)
    assert (
        "4 condition rows and 2 drug rows, plus 1 fallback provenance rows"
        in capsys.readouterr().out
    )
