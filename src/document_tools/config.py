import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "document_tools"
CACHE_DIR_ENV = "DOCUMENT_TOOLS_CACHE_DIR"
CACHE_DATA_DIR_ENV = "DOCUMENT_TOOLS_CACHE_DATA_DIR"
REDIS_URL_ENV = "DOCUMENT_TOOLS_REDIS_URL"
REDIS_NAMESPACE_ENV = "DOCUMENT_TOOLS_REDIS_NAMESPACE"
DATABASE_URL_ENV = "DOCUMENT_TOOLS_DATABASE_URL"
DEFAULT_DATABASE_URL = "postgresql://localhost/document_tools"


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
        path = Path(base).expanduser() / APP_NAME if base else Path.home() / ".cache" / APP_NAME

    path.mkdir(parents=True, exist_ok=True)
    return path


CACHE_DIR = get_cache_dir()
HTTP_CACHE_FILE = CACHE_DIR / "requests_cache.sqlite"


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


@dataclass(frozen=True)
class DatabaseConfig:
    """Configuration for persistent PostgreSQL storage."""

    url: str = DEFAULT_DATABASE_URL

    @classmethod
    def from_env(cls) -> "DatabaseConfig":
        return cls(url=os.environ.get(DATABASE_URL_ENV, DEFAULT_DATABASE_URL))


DATABASE_CONFIG = DatabaseConfig.from_env()

CROSSREF_API_TOKEN_ENV = "DOCUMENT_TOOLS_CROSSREF_API_TOKEN"  # noqa: S105 -- environment variable name
CROSSREF_MAILTO_ENV = "DOCUMENT_TOOLS_CROSSREF_MAILTO"


@dataclass(frozen=True)
class CrossrefConfig:
    """Optional Metadata Plus credentials and polite-pool identification."""

    api_token: str | None = field(default=None, repr=False)
    mailto: str | None = None

    @classmethod
    def from_env(cls) -> "CrossrefConfig":
        return cls(
            api_token=os.environ.get(CROSSREF_API_TOKEN_ENV, "").strip() or None,
            mailto=os.environ.get(CROSSREF_MAILTO_ENV, "").strip() or None,
        )


CROSSREF_CONFIG = CrossrefConfig.from_env()


def _mask_url(url: str | None) -> str | None:
    """Mask a password in a URL while preserving the rest for diagnostics."""
    if not url or "://" not in url or "@" not in url:
        return url

    scheme, rest = url.split("://", 1)
    credentials, host = rest.rsplit("@", 1)
    if ":" not in credentials:
        return url

    username, _ = credentials.split(":", 1)
    return f"{scheme}://{username}:***@{host}"


def get_config() -> dict[str, str | None]:
    """Return the resolved configuration currently in use."""
    config: dict[str, str | None] = {
        "cache_dir": str(CACHE_DIR),
        "cache_data_dir": str(CACHE_DATA_DIR),
        "http_cache_backend": "redis" if CACHE_CONFIG.redis_url else "sqlite",
        "database_url": _mask_url(DATABASE_CONFIG.url),
        "crossref_plus_enabled": str(bool(CROSSREF_CONFIG.api_token)).lower(),
        "crossref_mailto": CROSSREF_CONFIG.mailto,
    }
    if CACHE_CONFIG.redis_url:
        config["redis_url"] = _mask_url(CACHE_CONFIG.redis_url)
        config["redis_namespace"] = CACHE_CONFIG.redis_namespace
    else:
        config["http_cache_file"] = str(HTTP_CACHE_FILE)
    return config


def print_config() -> None:
    """Print the resolved configuration currently in use."""
    config = get_config()
    width = max(len(key) for key in config)
    for key, value in config.items():
        print(f"{key:<{width}} : {value}")


if __name__ == "__main__":
    print_config()
