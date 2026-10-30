# Documentation

For most users:

- [`usage.md`](usage.md) — configuration and normal API usage
- [`trial_condition_normalization.md`](trial_condition_normalization.md) — updating and storing clinical-trial condition normalization
- [`trial_term_mapper.md`](trial_term_mapper.md) — bundled SapBERT/USearch mapper setup, index refresh, and direct usage
- [`trial_terms.md`](trial_terms.md) — stored clinical-trial conditions and drugs

Maintenance-only documentation is deliberately separate:

- [`backfills/`](backfills/README.md) — optional historical/bulk data population and repair
- [`../migrations/README.md`](../migrations/README.md) — schema upgrades for existing PostgreSQL databases

Most installations do not need either migrations or backfills.

## Storage configuration

`document_tools` uses PostgreSQL for persistent application data and `requests-cache` for HTTP caching.

## PostgreSQL

Persistent tables are stored in PostgreSQL:

- `article_metadata`
- `pubmed_abstracts`
- `pmc_files`
- `trial_document`
- `aws_object_cache`

The only database dependency is `psycopg`:

```bash
pip install 'psycopg[binary]'
```

By default, the package connects to:

```text
postgresql://localhost/document_tools
```

Override this with:

```bash
export DOCUMENT_TOOLS_DATABASE_URL='postgresql://user:password@host/document_tools'
```

Tables are created automatically on first use.

## Article formatting

PubMed and PMC formatting conversions are delegated to the separate `biomed_article_converter` package. `document_tools` stores the original XML and lazily derives formatted representations only when an article is requested.

For PubMed abstracts, missing `text` and `md` values are generated with:

```python
from biomed_article_converter import convert_format

text = convert_format("xml", "txt", content, source_type="pubmed")
md = convert_format("xml", "md", content, source_type="pubmed")
```

For PMC articles, missing Markdown is generated with:

```python
md = convert_format("xml", "md", content, source_type="pmc")
```

The derived values are persisted back to PostgreSQL after conversion. Optional PMC bulk backfill stores XML with `md = NULL`; it does not eagerly convert the full archive.

ClinicalTrials.gov documents do **not** use `biomed_article_converter`; their Markdown rendering remains in `document_tools.parsers.clinical_trials`.

### Historical clinical trials

ClinicalTrials.gov records are stored as versioned rows in PostgreSQL using `(nct_id, trial_version)`. When historical versions are available, `cutoff_date="YYYY-MM-DD"` returns the newest stored version on or before that date. Loading historical records is optional; see [`backfills/trial_history.md`](backfills/trial_history.md).

## HTTP cache

HTTP responses use SQLite by default. The cache is stored in the platform-specific user cache directory:

| Platform | Default |
| --- | --- |
| Linux | `~/.cache/document_tools` |
| macOS | `~/Library/Caches/document_tools` |
| Windows | `%LOCALAPPDATA%\document_tools\Cache` |

Override the cache directory with:

```bash
export DOCUMENT_TOOLS_CACHE_DIR='/path/to/cache'
```

For concurrent workers, use Redis instead:

```bash
export DOCUMENT_TOOLS_REDIS_URL='redis://127.0.0.1:6379/0'
```

The Redis namespace defaults to `document_tools` and can be changed with:

```bash
export DOCUMENT_TOOLS_REDIS_NAMESPACE='my_namespace'
```

## Cache data

Downloaded or prepopulated resources, including PMC XML, are stored under:

```text
<CACHE_DIR>/data
```

Override this independently with:

```bash
export DOCUMENT_TOOLS_CACHE_DATA_DIR='/path/to/document_tools_data'
```

This directory may be prepopulated and shared between installations.

## Package structure

The package is organized by responsibility rather than upstream provider. Implementations live directly in these modules; there are no compatibility or private implementation shims.

```text
document_tools/
├── clients/
│   ├── ncbi.py              # shared NCBI HTTP/session helpers
│   ├── pubmed.py            # public PubMed client surface
│   ├── pubmed_metadata.py   # PubMed metadata retrieval
│   ├── pubmed_abstracts.py  # PubMed abstract retrieval
│   ├── pubmed_search.py     # PubMed search
│   ├── pmc.py               # PMC retrieval and high-level document loading
│   ├── pmc_aws.py           # PMC Open Access AWS retrieval
│   ├── ncbi_gene.py         # NCBI Gene requests
│   ├── litvar.py            # LitVar requests
│   └── clinical_trials.py   # ClinicalTrials.gov operations
├── parsers/
│   ├── pubmed.py            # PubMed metadata normalization
│   └── clinical_trials.py   # trial document normalization
├── db/
│   ├── articles.py          # article DB connection/table initialization
│   ├── pmc.py               # PMC persistence surface
│   ├── trials.py            # clinical-trial persistence surface
│   ├── aws.py               # PMC AWS cache persistence surface
│   └── postgres.py          # psycopg connection + generic DB helpers
├── cache/
│   └── http.py              # requests-cache + rate limiting
├── articles.py              # high-level article retrieval
├── config.py                # cache/database configuration
├── trial_condition_normalization.py  # condition mapping DB integration + CLI
├── citation.py
└── util.py
```

The same distribution also includes the optional `trial_term_mapper/` package used to build and query SapBERT/USearch ontology indexes. Install it with `poetry install -E trial-normalization`; see [`trial_term_mapper.md`](trial_term_mapper.md).

For direct API access:

```python
from document_tools.clients.pubmed import fetch_abstracts_from_api
from document_tools.clients.ncbi_gene import fetch_genes_from_api
from document_tools.clients.litvar import get_publications_related_to_variant
from document_tools.clients.clinical_trials import get_trial
```

For high-level article retrieval with persistence:

```python
from document_tools.articles import get_abstracts, get_documents, get_metadata

abstracts = get_abstracts(["39508255"])
articles = get_documents(["PMC1234567"])
```

Parsing helpers are exposed separately:

```python
from biomed_article_converter import split_articles_from_pubmed_xml
from document_tools.parsers.clinical_trials import build_trial_document
```

Database access is available through the PostgreSQL layer:

```python
from document_tools.db import connect

with connect() as conn:
    rows = conn.execute("SELECT pmid FROM pubmed_abstracts LIMIT 10").fetchall()
```

HTTP-session construction is isolated under the cache package:

```python
from document_tools.cache import setup_cached_session
```

## Testing

Run the unit tests from the repository root with:

```bash
pytest -q
```

External API tests use recorded real responses stored under `tests/data/api/`; test runs do not require network access or live NCBI/ClinicalTrials.gov services. Fixture provenance is documented in `tests/data/api/README.md`.
