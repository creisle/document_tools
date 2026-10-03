import os
import sys
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "document_tools"
CACHE_DIR_ENV = "DOCUMENT_TOOLS_CACHE_DIR"
CACHE_DATA_DIR_ENV = "DOCUMENT_TOOLS_CACHE_DATA_DIR"
REDIS_URL_ENV = "DOCUMENT_TOOLS_REDIS_URL"
REDIS_NAMESPACE_ENV = "DOCUMENT_TOOLS_REDIS_NAMESPACE"


def get_cache_dir() -> Path:
    """Return the platform-appropriate per-user cache directory for this app."""
    if cache_dir := os.environ.get(CACHE_DIR_ENV):
        path = Path(cache_dir).expanduser()
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Caches" / APP_NAME
    elif os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        path = (
            Path(base) / APP_NAME / "Cache"
            if base
            else Path.home() / "AppData" / "Local" / APP_NAME / "Cache"
        )
    else:
        base = os.environ.get("XDG_CACHE_HOME")
        path = (
            Path(base).expanduser() / APP_NAME
            if base
            else Path.home() / ".cache" / APP_NAME
        )

    path.mkdir(parents=True, exist_ok=True)
    return path


CACHE_DIR = get_cache_dir()


def get_cache_data_dir() -> Path:
    """Return the directory for cached/prepopulated application data."""
    if data_dir := os.environ.get(CACHE_DATA_DIR_ENV):
        path = Path(data_dir).expanduser()
    else:
        path = CACHE_DIR / "data"

    path.mkdir(parents=True, exist_ok=True)
    return path


CACHE_DATA_DIR = get_cache_data_dir()


@dataclass(frozen=True)
class CacheConfig:
    """Configuration for HTTP response caching."""

    redis_url: str | None = None
    redis_namespace: str = APP_NAME

    @classmethod
    def from_env(cls) -> "CacheConfig":
        return cls(
            redis_url=os.environ.get(REDIS_URL_ENV),
            redis_namespace=os.environ.get(REDIS_NAMESPACE_ENV, APP_NAME),
        )


CACHE_CONFIG = CacheConfig.from_env()
