# Cache and Data Configuration

`document_tools` uses two types of cached data:

1. **HTTP response cache** — managed by `requests-cache`
2. **Cache data** — downloaded or optionally prepopulated resources such as PMC XML files

By default, both are stored in the operating system's per-user cache directory. The package installation directory is not used for writable cache data.

## Default cache location

The base cache directory is platform dependent:

| Platform | Default |
| --- | --- |
| Linux | `~/.cache/document_tools` |
| macOS | `~/Library/Caches/document_tools` |
| Windows | `%LOCALAPPDATA%\document_tools\Cache` |

The default layout is approximately:

```text
document_tools/
├── requests_cache.sqlite
├── nct_requests_cache.sqlite
└── data/
    ├── pmc/
    │   ├── oa_bulk/
    │   ├── author_manuscripts/
    │   └── ...
    └── nct/
        └── ...
```

## HTTP caching

HTTP requests use SQLite by default and require no external services.

To use Redis instead, set:

```bash
export DOCUMENT_TOOLS_REDIS_URL="redis://127.0.0.1:6379/0"
```

When this variable is present, all `requests-cache` sessions use Redis rather than local SQLite cache files.

The Redis namespace defaults to:

```text
document_tools
```

and can be changed with:

```bash
export DOCUMENT_TOOLS_REDIS_NAMESPACE="my_namespace"
```

### Custom SQLite cache location

The base directory for local HTTP caches can be changed with:

```bash
export DOCUMENT_TOOLS_CACHE_DIR="/path/to/cache"
```

If Redis is enabled, the SQLite HTTP cache files are not used.

## Cache data

Downloaded and prepopulated resources are stored under:

```text
<CACHE_DIR>/data
```

For example, on Linux:

```text
~/.cache/document_tools/data
```

The cache-data directory can be overridden independently:

```bash
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/path/to/document_tools_data"
```

This is useful when PMC XML files or other resources have already been populated or are shared between installations.

For example:

```bash
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/projects/shared/document_tools_data"
```

`document_tools` uses resources already present in this directory and may populate missing resources as needed.

The expected directory structure should be preserved when supplying prepopulated data:

```text
document_tools_data/
├── pmc/
│   ├── oa_bulk/
│   └── author_manuscripts/
└── nct/
```

## Configuration variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `DOCUMENT_TOOLS_CACHE_DIR` | Base directory for local caches | OS user cache directory |
| `DOCUMENT_TOOLS_CACHE_DATA_DIR` | Downloaded/prepopulated data directory | `<CACHE_DIR>/data` |
| `DOCUMENT_TOOLS_REDIS_URL` | Enables Redis HTTP caching | unset |
| `DOCUMENT_TOOLS_REDIS_NAMESPACE` | Redis `requests-cache` namespace | `document_tools` |

## Typical configurations

### Local development

No configuration is required:

```bash
python my_script.py
```

SQLite HTTP caches and downloaded data are stored in the user's standard cache directory.

### Shared prepopulated data

```bash
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/projects/shared/document_tools_data"
python my_script.py
```

HTTP caching remains local SQLite while downloaded resources can be shared.

### Concurrent workers

For multiple concurrent workers, use Redis for HTTP caching:

```bash
export DOCUMENT_TOOLS_REDIS_URL="redis://redis.example.org:6379/0"
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/projects/shared/document_tools_data"

python my_script.py
```

This avoids concurrent writes to the `requests-cache` SQLite databases while allowing workers to use the same prepopulated cache data.
