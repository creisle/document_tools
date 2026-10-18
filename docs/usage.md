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

NCBI, Crossref, and ClinicalTrials.gov requests share this cache.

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

NCBI, Crossref, and ClinicalTrials.gov requests use the same cache.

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
| `DOCUMENT_TOOLS_CROSSREF_MAILTO` | Contact email for Crossref polite access | unset |
| `DOCUMENT_TOOLS_CROSSREF_API_TOKEN` | Optional Crossref Metadata Plus token | unset |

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
from document_tools.config import print_config

print_config()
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


## Article retrieval

Use one entry point for abstracts, regardless of the identifier or source:

```python
from document_tools.articles import get_abstracts, get_documents, get_metadata

abstracts = get_abstracts(
    ["39508255", "PMC8279135", "https://doi.org/10.1000/example"], strict=False
)
print(abstracts[["requested_id", "source", "pmid", "pmcid", "doi", "text"]])

full_text = get_documents(["PMC8279135"])
metadata = get_metadata(["39508255", "PMC8279135"])
```

`get_abstracts` accepts PMIDs, PMCIDs, bare DOIs, and DOI URLs. Identifier
normalization and resolution happen automatically. It prefers PubMed abstracts
and falls back to Crossref. For PMCID inputs, it resolves the PMID first; if no
PubMed abstract is available, it extracts the abstract from PMC before trying
Crossref. Only abstract content is returned.

Results follow input order and include `requested_id` and `source` (`pubmed`,
`pmc`, or `crossref`). Unavailable fields, including PMID for Crossref-only
articles, are null. Repeated inputs retain separate rows; a DOI with multiple
usable PubMed matches can return multiple rows. `strict=False` omits unresolved
inputs; `strict=True` raises after all applicable sources have been tried.
Network, database, and conversion errors propagate in either mode.

`get_documents` retrieves PMC full text. `get_metadata` accepts PMID and PMCID
inputs. Each function accepts an optional existing database `conn` and leaves
caller-supplied connections open.

## Keyword search

```python
from document_tools.clients.crossref import crossref_keyword_search
from document_tools.articles import get_abstracts

dois = crossref_keyword_search("BB102", max_citations=100, has_abstract=True)
abstracts = get_abstracts(dois)
```

Crossref search returns DOIs in relevance order and handles pagination
internally. Returned metadata and abstracts are cached automatically, so the
subsequent `get_abstracts(dois)` call can reuse Crossref content without fetching
each Crossref record again. PubMed is still preferred when an abstract is available. `max_citations=None` retrieves all hits; zero returns no hits.
Results are restricted to deposited abstracts by default. Set
`has_abstract=False` to include works without deposited abstracts. Optional `filters`
use Crossref API names, for example `{"from-pub-date": "2024-01-01"}`.
Search terms use Crossref's matching rules rather than PubMed Boolean syntax.

## Optional Crossref configuration

Crossref's public API requires no token. Set a contact email for polite access,
and optionally a Metadata Plus subscription token, before importing the package:

```bash
export DOCUMENT_TOOLS_CROSSREF_MAILTO="you@example.org"
export DOCUMENT_TOOLS_CROSSREF_API_TOKEN="your-metadata-plus-token"
```

Caching, rate limits, and adapter retries are configured automatically. Tokens
are omitted from configuration output; cached metadata is shared across users.

### Batched Crossref DOI metadata

```python
from document_tools.clients.crossref import fetch_works_from_api

records = fetch_works_from_api(dois, batch_size=50)
```

DOIs are normalized and deduplicated; the returned dictionary follows input order
and omits unregistered works. Batches return full metadata, including deposited
abstracts when available, using the 1 request/second list session. `batch_size`
accepts integers from 1 to 1000 (default 50). Singletons and DOIs containing commas
use individual work lookups. Custom sessions must respect list-request limits.
HTTP caching is per batch; unified abstract retrieval also caches records by DOI
in the database, so fresh database rows are excluded before batching.

### Fast DOI-to-PMID cache lookups

PubMed metadata DOIs are normalized on write and looked up with `WHERE doi = %s`
using `idx_article_metadata_doi`. Existing databases must apply
`migrations/0004_index_normalized_metadata_dois.sql` once to normalize old rows
and create the index. A cache miss still searches PubMed and verifies the DOI.

### Batched PubMed DOI resolution

`articles.get_abstracts(dois)` now looks up cached DOI mappings in groups of 200,
searches missing DOIs in OR queries of 50, and combines the candidate PMIDs for
metadata retrieval in the existing batches of 50. Matching verifies each returned
DOI and preserves multiple PMIDs per DOI. PMID-to-DOI fallback is batched too.
PubMed abstracts still take precedence over Crossref. No caller change is needed.

For direct identifier resolution, use
`identifiers.dois_to_pmids(dois, search_batch_size=50)` or
`identifiers.pmids_to_dois(pmids)`. Single-identifier functions remain supported.
Long search queries use POST, with the same HTTP cache and adapter retries.
Confirmed search misses are also cached per DOI for seven days. Expired misses
bypass old HTTP search responses when checked again. Errors and incomplete
metadata are not recorded as negative lookups.
For 1,000 uncached DOIs, the default is 20 searches instead of 1,000, plus any
extra pagination. Metadata and abstract retrieval remain batched separately.

### Expiring PubMed DOI misses

Existing databases must apply `migrations/0005_add_pubmed_doi_misses.sql`.
`articles.get_abstracts(dois)` skips fresh confirmed PubMed misses even when
DOIs are regrouped into different batches, while continuing Crossref fallback.

```python
df = get_abstracts(dois, pubmed_miss_expiry_days=7)
df = get_abstracts(dois, refresh_pubmed_misses=True)
```

Set `pubmed_miss_expiry_days=0` to bypass the miss and HTTP search caches without
storing new misses. Direct DOI resolvers accept `expiry_days` and `force_refresh`.
Positive matches in the metadata table still take precedence. Expired rows are
ignored and updated when checked again; expiry does not physically delete rows.

### Oncology journal preset

```python
from document_tools.clients.crossref import CANCER_JOURNAL_ISSNS, crossref_keyword_search

dois = crossref_keyword_search("BB102", cancer_journals_only=True)
```

`CANCER_JOURNAL_ISSNS` maps each journal name to its print and online ISSNs. The
preset includes Cancer Research, Molecular Cancer Therapeutics, Clinical Cancer
Research, Cancer Immunology Research, Journal of Clinical Oncology, Annals of
Oncology, Blood, HemaSphere, Hematological Oncology, Journal for ImmunoTherapy of
Cancer, Neuro-Oncology, and International Journal of Radiation Oncology, Biology,
Physics. It filters entire
journals; it does not isolate conference abstracts or exclude PubMed-indexed
articles. The abstract requirement remains enabled by default.

For a custom set, pass `filters={"issn": ["0008-5472", "1078-0432"]}`. Lists
become repeated filters with OR semantics; different filters combine with AND.
The preset preserves an explicit narrower ISSN selection within its journals
and raises if that selection contains any ISSN outside the preset.

### Title-only Crossref searches

```python
dois = crossref_keyword_search("BB102", query_field="query.title", cancer_journals_only=True)
```

`query_field="query"` remains the default broad search. `"query.title"` restricts
matching to article titles. `"query.bibliographic"` is no longer accepted. Both
options retain Crossref's matching rules and the default abstract requirement.

---

## Incremental ClinicalTrials.gov synchronization

Import the pinned Hugging Face history **once** using
`python scripts/build_trial_history.py`. The completed import initializes
`trial_sync_state.last_synced_through` to the latest posting date covered by
that historical snapshot. Subsequent imports use the ClinicalTrials.gov API:

```bash
python scripts/update_trials.py
```

The updater reads the single saved watermark, searches for all study updates
from that date through the database's current date **inclusively**, and
includes previously unseen NCT IDs. It downloads current records without
using the HTTP cache and inserts only missing `(nct_id, trial_version)` pairs.
Existing versions and their condition normalizations are left untouched.
The watermark advances only after a successful strict run. Failed runs can be
retried safely; the date overlap is intentional to avoid missing same-day
postings.

To inspect the changed NCT IDs without fetching studies or writing to the
database:

```bash
python scripts/update_trials.py --dry-run
```

For recovery, replay an earlier date with `--since YYYY-MM-DD`. This may go
backward but cannot jump ahead of the saved watermark. `--days` and
`--expiry-days` are no longer used by the routine updater. Full refresh of all
stored records remains available separately through `update_all_trials_in_db()`
for explicit maintenance, not scheduled incremental synchronization.

Inspect the saved watermark:

```sql
SELECT source, last_synced_through, last_updated_at
FROM trial_sync_state;
```

Note: the ClinicalTrials.gov v2 API exposes the current trial record. It does
not reconstruct intermediate historical versions that were superseded between
API synchronization runs.
