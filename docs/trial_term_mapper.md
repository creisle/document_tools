# Trial condition mapper internals

`trial_term_mapper` is bundled inside the `document-tools` distribution and provides the SapBERT/USearch disease index used by clinical-trial condition normalization. It is an implementation package rather than a separate end-user tool.

Install the optional normalization dependencies with:

```bash
poetry install -E trial-normalization
```

The extra includes PyTorch, Transformers, USearch, PyArrow, FileLock, tqdm, and `pori-python` for GraphKB access.

## Refreshing the disease index

Use the main normalization command:

```bash
poetry run document-tools-trial-normalization --refresh-index
```

This exports the current GraphKB disease terms and incrementally updates the local SapBERT/USearch index. GraphKB credentials are read from `GRAPHKB_USER` and `GRAPHKB_PASS`; `GRAPHKB_URL` optionally overrides the API URL.

Use `--rebuild` only when intentionally rebuilding the index from scratch. Other useful options are `--batch-size` and `--base-dir`.

By default mapper files live under:

```text
<DOCUMENT_TOOLS_CACHE_DIR>/trial_term_mapper/
```

The directory contains:

```text
disease_terms.csv
disease.usearch
disease.usearch.json
disease_metadata.parquet
graphkb_requests.sqlite
```

`--base-dir` overrides this location for a particular operation.

## Python API

Most callers should use `document_tools.trial_condition_normalization.normalize_conditions()`. The lower-level mapper remains available for tests or specialized use:

```python
from trial_term_mapper import SapBERTMapper

mapper = SapBERTMapper()
mapper.load()
matches = mapper.search("renal cell cancer", top_k=5)
```

The mapper is currently disease-only because its only package integration is ClinicalTrials.gov condition normalization. Therapy mapping can be added later if a concrete package use case requires it.
