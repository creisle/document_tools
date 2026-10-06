# Usage

`document_tools` supports:

- SQLite or Redis for HTTP response caching
- PostgreSQL for persistent application data
- Optional prepopulated cache-data directories for PMC XML and related resources

## Basic usage

No cache configuration is required for local use.

```python
from document_tools.articles import get_abstracts

article = get_abstracts(["12345678"])
```

HTTP responses are cached automatically in the user's standard application cache directory.

On Linux, this is typically:

```text
~/.cache/document_tools/
```

The default HTTP cache is:

```text
~/.cache/document_tools/requests_cache.sqlite
```

Both NCBI and ClinicalTrials.gov requests share this cache.

---

## PostgreSQL

Persistent application data is stored in PostgreSQL.

By default, `document_tools` connects to:

```text
postgresql://localhost/document_tools
```

To use another database, set:

```bash
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://user:password@host:5432/document_tools"
```

For example:

```bash
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://document_tools:secret@localhost/document_tools"
```

The required tables are created automatically when first used.

### Creating the database

A minimal local setup is:

```bash
createdb document_tools
```

Then run Python normally:

```bash
python my_script.py
```

If authentication or a non-default host is required, set `DOCUMENT_TOOLS_DATABASE_URL`.

---

## Redis HTTP caching

SQLite is used for HTTP caching by default.

For concurrent workers, Redis can be enabled with:

```bash
export DOCUMENT_TOOLS_REDIS_URL="redis://127.0.0.1:6379/0"
```

No application code changes are required.

For example:

```bash
export DOCUMENT_TOOLS_REDIS_URL="redis://127.0.0.1:6379/0"
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://localhost/document_tools"

python my_script.py
```

When Redis is enabled, the local SQLite HTTP cache is not used.

### Redis namespace

The default Redis namespace is:

```text
document_tools
```

It can be changed with:

```bash
export DOCUMENT_TOOLS_REDIS_NAMESPACE="my_project"
```

This is useful when multiple applications use the same Redis server.

---

## Local SQLite HTTP cache

Without Redis:

```bash
unset DOCUMENT_TOOLS_REDIS_URL
```

`document_tools` uses:

```text
<CACHE_DIR>/requests_cache.sqlite
```

Both NCBI and ClinicalTrials.gov requests use the same cache.

The base cache directory can be overridden with:

```bash
export DOCUMENT_TOOLS_CACHE_DIR="/path/to/cache"
```

For example:

```bash
export DOCUMENT_TOOLS_CACHE_DIR="/scratch/$USER/document_tools"
```

which produces:

```text
/scratch/<user>/document_tools/requests_cache.sqlite
```

---

## Cache data

Large downloaded resources such as PMC XML files are stored separately from the HTTP response cache.

By default:

```text
<CACHE_DIR>/data
```

For example:

```text
~/.cache/document_tools/data
```

A different location can be supplied with:

```bash
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/projects/shared/document_tools_data"
```

This is useful for shared or prepopulated resources.

For example:

```text
/projects/shared/document_tools_data/
├── pmc/
│   ├── oa_bulk/
│   └── author_manuscripts/
└── nct/
```

Existing files are reused where possible, and missing resources may be populated by `document_tools`.

---

## Recommended local configuration

For a single-user workstation:

```bash
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://localhost/document_tools"
```

No Redis configuration is needed.

This gives:

```text
HTTP cache       SQLite
Persistent data  PostgreSQL
Cache data       User cache directory
```

---

## Recommended concurrent configuration

For multiple workers:

```bash
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://document_tools:secret@db-host/document_tools"
export DOCUMENT_TOOLS_REDIS_URL="redis://redis-host:6379/0"
export DOCUMENT_TOOLS_CACHE_DATA_DIR="/projects/shared/document_tools_data"
```

This gives:

```text
HTTP cache       Redis
Persistent data  PostgreSQL
Cache data       Shared filesystem
```

This configuration avoids SQLite write contention while allowing workers to share both HTTP cache entries and persistent records.

---

## Environment variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `DOCUMENT_TOOLS_DATABASE_URL` | PostgreSQL connection URL | `postgresql://localhost/document_tools` |
| `DOCUMENT_TOOLS_REDIS_URL` | Enable Redis HTTP caching | unset |
| `DOCUMENT_TOOLS_REDIS_NAMESPACE` | Redis cache namespace | `document_tools` |
| `DOCUMENT_TOOLS_CACHE_DIR` | Base local cache directory | OS application cache directory |
| `DOCUMENT_TOOLS_CACHE_DATA_DIR` | XML and other cached resource directory | `<CACHE_DIR>/data` |

---

## Migrating existing SQLite data

Existing persistent SQLite databases can be imported into PostgreSQL using the included migration script.

Configure PostgreSQL first:

```bash
export DOCUMENT_TOOLS_DATABASE_URL="postgresql://localhost/document_tools"
```

Then run the migration script against the existing data.

The migration uses PostgreSQL upserts, so records with existing natural keys are updated rather than duplicated.

HTTP cache data is separate. Existing `requests-cache` SQLite caches can be imported into Redis independently if required.

---

## Checking configuration

Configuration can be inspected directly from Python:

```python
from document_tools.config import CACHE_CONFIG, DATABASE_CONFIG

print(CACHE_CONFIG.cache_dir)
print(CACHE_CONFIG.cache_data_dir)
print(CACHE_CONFIG.redis_url)

print(DATABASE_CONFIG.url)
```

This can be useful when debugging deployment configuration or confirming which cache locations are active.

## Historical ClinicalTrials.gov records

ClinicalTrials.gov records are stored as versioned rows in the same `trial_document` table. Each version is keyed by `(nct_id, trial_version)`. Historical versions can be preloaded with:

```bash
python scripts/build_trial_history.py --help
```

Normal lookups return the newest stored version. For retrospective work, request the newest version available on or before a date:

```python
from document_tools.clients.clinical_trials import get_trials

df = get_trials(["NCT02933242"], cutoff_date="2024-01-01")
```

Historical reads are database-only and do not call ClinicalTrials.gov. Current reads use `trial_lookup.last_checked_at` to decide whether a live refresh is required.
