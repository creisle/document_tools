import sys
from types import ModuleType

import pandas as pd
import pytest

pytest.importorskip("filelock")
pytest.importorskip("tqdm")
pytest.importorskip("usearch")

from trial_term_mapper.gkb import export_terms, refresh, terms_to_frame


def test_export_is_deterministic_and_versions_sort_naturally():
    terms = [
        {"name": "older", "sourceId": "1", "sourceIdVersion": "9", "source": {"name": "DOID"}},
        {"name": "newer", "sourceId": "1", "sourceIdVersion": "10", "source": {"name": "DOID"}},
        {"name": "trial term", "sourceId": "2", "source": {"name": "clinicaltrials.gov"}},
        {"name": "C123", "sourceId": "3", "source": {"name": "DOID"}},
    ]
    frame = terms_to_frame(terms)
    pd.testing.assert_frame_equal(frame, terms_to_frame(terms[::-1]))
    assert set(frame.synonym) == {"older", "newer"}
    assert set(frame.preferred_name) == {"newer"}


def test_export_defaults_to_cache_and_forces_fresh_queries(tmp_path, monkeypatch):
    calls = {}

    class Connection:
        def __init__(self, *args, **kwargs):
            calls["connection"] = kwargs

        def query(self, *args, **kwargs):
            calls["query"] = kwargs
            return [{"name": "alpha", "sourceId": "1", "source": {"name": "DOID"}}]

    module = ModuleType("pori_python.graphkb.util")
    module.GraphKBConnection = Connection
    monkeypatch.setitem(sys.modules, "pori_python.graphkb.util", module)
    monkeypatch.setenv("GRAPHKB_PASS", "test-password")
    monkeypatch.setenv("GRAPHKB_USER", "test-user")
    monkeypatch.setenv("TRIAL_TERM_MAPPER_CACHE_DIR", str(tmp_path))
    output = export_terms("disease")
    assert output == tmp_path / "disease_terms.csv"
    assert calls["query"]["force_refresh"] is True
    assert calls["connection"]["cache_name"] == str(tmp_path / "graphkb_requests.sqlite")
    assert calls["connection"]["use_global_cache"] is True
    assert calls["connection"]["username"] == "test-user"
    assert calls["connection"]["password"] == "test-password"
    assert pd.read_csv(output).synonym.tolist() == ["alpha"]
    assert export_terms("therapy", tmp_path / "custom.csv") == tmp_path / "custom.csv"


def test_refresh_exports_and_syncs_both_indexes(tmp_path, monkeypatch):
    from trial_term_mapper import gkb, mapper

    calls = []

    def fake_export(entity_type, **kwargs):
        calls.append(("export", entity_type))
        return tmp_path / f"{entity_type}_terms.csv"

    class Mapper:
        def __init__(self, **kwargs):
            pass

        def sync(
            self, entity_type, terms_path=None, base_dir=None, *, batch_size=128, rebuild=False
        ):
            assert entity_type in ("disease", "therapy")
            calls.append(("sync", terms_path.name, batch_size, rebuild))

    monkeypatch.setattr(gkb, "export_terms", fake_export)
    monkeypatch.setattr(mapper, "SapBERTMapper", Mapper)
    refresh(base_dir=tmp_path, batch_size=32, rebuild=True)
    assert calls == [
        ("export", "disease"),
        ("sync", "disease_terms.csv", 32, True),
        ("export", "therapy"),
        ("sync", "therapy_terms.csv", 32, True),
    ]


def test_connection_options_use_graphkb_environment(monkeypatch):
    from trial_term_mapper.gkb import connection_options

    monkeypatch.setenv("GRAPHKB_USER", "env-user")
    monkeypatch.setenv("GRAPHKB_PASS", "env-pass")
    monkeypatch.setenv("GRAPHKB_URL", "https://env.example/api")
    assert connection_options() == {
        "url": "https://env.example/api",
        "username": "env-user",
        "password": "env-pass",
    }
    assert connection_options(username="cli-user")["password"] == "env-pass"
    assert connection_options(password="cli-pass")["username"] == "env-user"
    assert connection_options("https://cli.example/api", "cli-user", "cli-pass") == {
        "url": "https://cli.example/api",
        "username": "cli-user",
        "password": "cli-pass",
    }


def test_missing_credentials_error_does_not_expose_password(monkeypatch):
    import pytest

    from trial_term_mapper.gkb import connection_options

    monkeypatch.delenv("GRAPHKB_USER", raising=False)
    monkeypatch.setenv("GRAPHKB_PASS", "private-test-password")
    with pytest.raises(ValueError, match="--username or GRAPHKB_USER") as error:
        connection_options()
    assert "private-test-password" not in str(error.value)
    monkeypatch.delenv("GRAPHKB_PASS")
    with pytest.raises(ValueError, match="--password or GRAPHKB_PASS"):
        connection_options(username="user")


def test_explicit_export_credentials_override_environment(tmp_path, monkeypatch):
    calls = {}

    class Connection:
        def __init__(self, **kwargs):
            calls.update(kwargs)

        def query(self, *args, **kwargs):
            return []

    module = ModuleType("pori_python.graphkb.util")
    module.GraphKBConnection = Connection
    monkeypatch.setitem(sys.modules, "pori_python.graphkb.util", module)
    monkeypatch.setenv("GRAPHKB_USER", "env-user")
    monkeypatch.setenv("GRAPHKB_PASS", "env-pass")
    export_terms("disease", base_dir=tmp_path, username="cli-user", password="cli-pass")
    assert calls["username"] == "cli-user"
    assert calls["password"] == "cli-pass"
