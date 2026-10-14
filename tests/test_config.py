# ruff: noqa: S105, S106 -- deliberately fake credentials in authentication tests
from __future__ import annotations

from document_tools.config import CacheConfig, DatabaseConfig


def test_cache_config_from_environment(monkeypatch):
    monkeypatch.setenv("DOCUMENT_TOOLS_REDIS_URL", "redis://cache:6379/2")
    monkeypatch.setenv("DOCUMENT_TOOLS_REDIS_NAMESPACE", "test-documents")

    config = CacheConfig.from_env()

    assert config.redis_url == "redis://cache:6379/2"
    assert config.redis_namespace == "test-documents"


def test_database_config_from_environment(monkeypatch):
    url = "postgresql://user:pass@db/document_tools"
    monkeypatch.setenv("DOCUMENT_TOOLS_DATABASE_URL", url)

    assert DatabaseConfig.from_env().url == url


def test_crossref_config_from_environment(monkeypatch):
    from document_tools.config import CrossrefConfig

    monkeypatch.setenv("DOCUMENT_TOOLS_CROSSREF_API_TOKEN", " example-token ")
    monkeypatch.setenv("DOCUMENT_TOOLS_CROSSREF_MAILTO", " user@example.org ")
    config = CrossrefConfig.from_env()
    assert config.api_token == "example-token"
    assert config.mailto == "user@example.org"
    assert "example-token" not in repr(config)


def test_crossref_config_optional(monkeypatch):
    from document_tools.config import CrossrefConfig

    monkeypatch.delenv("DOCUMENT_TOOLS_CROSSREF_API_TOKEN", raising=False)
    monkeypatch.delenv("DOCUMENT_TOOLS_CROSSREF_MAILTO", raising=False)
    assert CrossrefConfig.from_env().api_token is None
    assert CrossrefConfig.from_env().mailto is None


def test_configuration_output_does_not_expose_token(monkeypatch, capsys):
    from document_tools import config

    monkeypatch.setattr(
        config, "CROSSREF_CONFIG", config.CrossrefConfig(api_token="secret-test-value")
    )
    settings = config.get_config()
    assert settings["crossref_plus_enabled"] == "true"
    assert "secret-test-value" not in str(settings)
    config.print_config()
    assert "secret-test-value" not in capsys.readouterr().out
