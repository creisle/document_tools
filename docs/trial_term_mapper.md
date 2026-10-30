# Trial term mapper

`trial_term_mapper` is bundled with `document-tools` and provides SapBERT/USearch mapping of disease and therapy terms to GraphKB ontology concepts. Its dependencies are optional:

```bash
poetry install -E trial-normalization
```

## Refresh indexes from GraphKB

```bash
export GRAPHKB_USER="your-username"
export GRAPHKB_PASS="your-password"
poetry run trial-term-mapper refresh
```

This exports the current GraphKB disease and therapy terms and incrementally synchronizes both indexes. Restrict the refresh when only one index is needed:

```bash
poetry run trial-term-mapper refresh --entity-types disease
```

Use `--rebuild` for a full rebuild. `GRAPHKB_URL` or `--url` can override the API endpoint.

## Cache

Indexes, metadata, manifests, GraphKB exports, and the GraphKB request cache share the mapper cache directory. Override it with `TRIAL_TERM_MAPPER_CACHE_DIR` or `--base-dir`.

The default is the platform-specific user cache directory under `trial_term_mapper`.

## Python API

```python
from trial_term_mapper import SapBERTMapper

mapper = SapBERTMapper()
mapper.load("disease")
matches = mapper.search("renal cell cancer", top_k=5, min_similarity=0.95)
```

Each match contains `concept_id`, `ontology`, `preferred_name`, `matched_synonym`, and `similarity`.

The same mapper supports therapy terms:

```python
mapper.load("therapy")
matches = mapper.search("trastuzumab", top_k=5)
```

## Sync from an existing term snapshot

A GraphKB export is not required if you already have a CSV containing:

```text
concept_id,ontology,preferred_name,synonym
```

```bash
poetry run trial-term-mapper sync \
  --entity-type disease \
  --terms disease_terms.csv
```

If `--terms` is omitted, the mapper uses the cached `disease_terms.csv` or `therapy_terms.csv` snapshot.

## Batch mapping

The mapper CLI accepts JSONL with `term` and `entity_type` fields:

```bash
poetry run trial-term-mapper search \
  --text queries.jsonl \
  --output matches.jsonl \
  --top-k 5
```

## Index behavior

Incremental synchronization encodes only new synonyms, removes deleted vectors, and updates preferred names. Index manifests record model configuration, embedding dimension, checksums, and the next vector ID. Configuration changes require `--rebuild`.
