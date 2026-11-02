# document-tools

Python utilities for retrieving, caching, and storing biomedical literature and clinical-trial records, including PubMed abstracts, PMC articles, and ClinicalTrials.gov data.

## Requirements

- Python 3.11–3.14
- PostgreSQL for persistent storage

## Install

```bash
pip install .
```

For development, use `poetry install`. Optional Redis caching and trial-condition normalization dependencies are described in the [usage guide](docs/usage.md).

## Quick start

Create the default database (or configure `DOCUMENT_TOOLS_DATABASE_URL`):

```bash
createdb document_tools
```

```python
from document_tools.articles import get_abstracts, get_documents

abstracts = get_abstracts(["39508255"])
articles = get_documents(["PMC1234567"])
```

Tables are initialized automatically. See [usage and configuration](docs/usage.md) for database credentials, caching options, and additional APIs.

## Limitations

Clinical-trial records are stored by version, but PubMed abstracts and PMC articles are not versioned and are not refreshed after their initial fetch. Previously retrieved literature may therefore differ from the current source.

## Documentation

See the [documentation index](docs/README.md) for storage and architecture, condition normalization, and historical data imports and maintenance.
