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
