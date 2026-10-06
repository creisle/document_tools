# Storage configuration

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

`bioc` and `bioconverters` are not dependencies of `document_tools`.

### Historical clinical trials

ClinicalTrials.gov records are stored as versioned rows in PostgreSQL using `(nct_id, trial_version)`. Historical versions can be preloaded with `scripts/build_trial_history.py`. By default, trial lookups return the newest stored version; pass `cutoff_date="YYYY-MM-DD"` to return the newest version available on or before a retrospective date. Historical reads do not call ClinicalTrials.gov.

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


## Optional PMC bulk setup

PMC XML can be prepopulated from NCBI's bulk archive listings. This is optional because the current bulk XML paths are exposed under NCBI's `deprecated` FTP tree and may not remain available indefinitely. Normal on-demand article retrieval does not require this setup.

The setup uses the configured cache-data directory (`DOCUMENT_TOOLS_CACHE_DATA_DIR`, or `<CACHE_DIR>/data` by default). No Snakemake installation is required.

Download and extract the filesystem cache:

```bash
python -m document_tools.setup.pmc_ftp all
```

The steps can also be run independently:

```bash
python -m document_tools.setup.pmc_ftp download
python -m document_tools.setup.pmc_ftp extract
```

Existing archives and extracted archives are skipped, so both commands are safe to rerun. Baseline archives are extracted concurrently; incremental archives are applied sequentially in date order.

Historical OCR archives are not part of the default setup. Include them explicitly when needed:

```bash
python -m document_tools.setup.pmc_ftp download --historical-ocr
```

The default `all` command only prepopulates the filesystem. It intentionally does **not** load every article into PostgreSQL. Full database backfill is a separate explicit operation. Backfill stores the source XML only; Markdown is generated lazily when a document is requested:

```bash
python -m document_tools.setup.pmc_ftp backfill
```

Use `--batch-size` to control PostgreSQL backfill batches and `--workers` to control parallel baseline extraction:

```bash
python -m document_tools.setup.pmc_ftp extract --workers 16
python -m document_tools.setup.pmc_ftp backfill --batch-size 2000
```

A one-off cache-data location can be supplied without changing the environment:

```bash
python -m document_tools.setup.pmc_ftp all --data-dir /projects/shared/document_tools_data
```

## Migrating existing SQLite tables

The migration utility accepts any combination of the existing SQLite databases and writes them into the configured PostgreSQL database:

```bash
export DOCUMENT_TOOLS_DATABASE_URL='postgresql://user:password@host/document_tools'

python scripts/migrate_sqlite_to_postgres.py \
    --articles-db /path/to/articles_db.sqlite \
    --trials-db /path/to/trials_db.sqlite \
    --aws-db /path/to/pmc_aws.sqlite
```

The migration uses PostgreSQL upserts and can be rerun safely.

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
├── setup/
│   └── pmc_ftp.py           # optional PMC bulk download/extract/backfill
├── articles.py              # high-level article retrieval
├── config.py                # cache/database configuration
├── citation.py
└── util.py
```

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

### Article XML parsing and conversion

PubMed/PMC XML structure and format conversion are owned by `biomed_article_converter`, not `document_tools`:

```python
from biomed_article_converter import (
    convert_format,
    is_abstract_only,
    split_articles_from_pubmed_xml,
)

md = convert_format("xml", "md", xml, source_type="pmc")
abstract_only = is_abstract_only(xml, source_type="pmc")
articles = split_articles_from_pubmed_xml(pubmed_batch_xml)
```

`document_tools` is responsible for fetching, caching, persistence, and orchestration. ClinicalTrials.gov formatting remains internal to `document_tools`.
