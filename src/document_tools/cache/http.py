"""HTTP cache/session construction shared by all external API clients."""

import requests_cache
from requests_ratelimiter import LimiterAdapter
from urllib3.util import Retry

from ..config import CACHE_CONFIG, CacheConfig


def setup_cached_session(
    cache_name: str,
    per_second: int = 2,
    backoff_factor: int = 5,
    cache_config: CacheConfig = CACHE_CONFIG,
    **kwargs,
):
    """Create a requests-cache session.

    SQLite is the zero-configuration default. If ``DOCUMENT_TOOLS_REDIS_URL``
    is configured, all sessions share the configured Redis namespace instead.
    """
    if "backend" not in kwargs:
        if cache_config.redis_url:
            try:
                from redis import Redis
            except ImportError as err:
                raise ImportError("Redis caching requires the 'redis' package") from err

            kwargs["backend"] = "redis"
            kwargs["cache_name"] = cache_config.redis_namespace
            kwargs["connection"] = Redis.from_url(cache_config.redis_url)
        else:
            kwargs["backend"] = "sqlite"
            kwargs["cache_name"] = cache_name
    else:
        kwargs.setdefault("cache_name", cache_name)

    session = requests_cache.CachedSession(**kwargs)
    retry = Retry(
        total=5,
        connect=3,
        read=3,
        status=5,
        backoff_factor=backoff_factor,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )
    session.mount(
        "https://", LimiterAdapter(per_second=per_second, per_host=True, max_retries=retry)
    )
    return session
