# Shared condition ontology normalization

`document_tools` includes the `trial_term_mapper` package in the same distribution. The mapper uses SapBERT embeddings and USearch indexes to map raw clinical-trial disease terms to GraphKB ontology concepts, while `document_tools.trial_condition_normalization` handles database integration and provenance.

The normalization dependencies are optional because most users only need to consume mappings that already exist in the database:

```bash
poetry install -E trial-normalization
```

The extra installs the embedding/index stack and GraphKB client required to refresh mapper indexes and generate new mappings. A normal `document-tools` install does not install PyTorch, Transformers, USearch, or GraphKB dependencies.

`trial_condition` remains version-specific: `(nct_id, trial_version, name, source)` records which condition names a trial reported, derived, or extracted at that point in time. `trial_condition_normalization` stores reusable ontology mappings once per original condition name, independently of trial IDs and versions. `trial_condition_normalization_attempt` records condition names that were processed but produced no match.

| Column | Purpose |
| --- | --- |
| `condition_name` | Exact name as stored in `trial_condition.name` |
| `ontology` | Source ontology, for example NCIT or MONDO |
| `term_id`, `term_name` | Concept ID and preferred label |
| `score`, `mapper_version`, `mapped_at` | Normalization score and provenance |

The primary key is `(condition_name, ontology, term_id)`. A condition can therefore retain multiple ontology matches. Newly synced trial versions automatically share any existing mapping for the same original condition name.

Failed normalization attempts are stored separately with `status='no_match'`, the mapper version, and the attempt timestamp. Normal normalization runs skip both successfully mapped names and names already recorded as `no_match`, avoiding repeated searches for terms the current index cannot resolve. Use `--all` to deliberately retry all condition names after changing or rebuilding the mapper/index.

Existing databases created before the shared normalization schema should follow the one-time upgrade instructions in [`../migrations/README.md`](../migrations/README.md).

## Package APIs

Database-side normalization is exposed directly from `document_tools`:

```python
from document_tools.trial_condition_normalization import (
    export_conditions,
    import_mappings,
    normalize_conditions,
    parse_mappings,
)
```

The bundled mapper can also be used independently:

```python
from trial_term_mapper import SapBERTMapper

mapper = SapBERTMapper()
mapper.load()
matches = mapper.search("renal cell cancer", top_k=5)
```

See [`trial_term_mapper.md`](trial_term_mapper.md) for index refresh, cache configuration, and mapper-specific usage.

## Updating normalization

### 1. Refresh the disease index

Refresh GraphKB terms and incrementally update the local disease index:

```bash
poetry run document-tools-trial-normalization --refresh-index
```

GraphKB credentials can be supplied with `GRAPHKB_USER` and `GRAPHKB_PASS`; `GRAPHKB_URL` optionally overrides the API URL. Existing indexes are updated incrementally. Use `--rebuild` only when intentionally rebuilding the vector index from scratch.

### 2. Normalize new condition names

Map only condition names that do not yet have a stored normalization:

```bash
poetry run document-tools-trial-normalization --normalize
```

By default, this loads the cached disease index and searches condition names that have neither a stored mapping nor a previous `no_match` attempt. Matches must have a SapBERT similarity of at least `0.5`. Successful matches are stored in `trial_condition_normalization`; failed searches are recorded in `trial_condition_normalization_attempt` and skipped on subsequent normal runs.

Useful options include:

```bash
# Override the default minimum SapBERT similarity of 0.5.
poetry run document-tools-trial-normalization \
  --normalize \
  --min-similarity 0.75

# Retain more candidate concepts per raw condition.
poetry run document-tools-trial-normalization \
  --normalize \
  --top-k 10

# Intentionally retry every stored condition name, including previous no-match attempts.
poetry run document-tools-trial-normalization --normalize --all
```

`--base-dir` overrides the default `<DOCUMENT_TOOLS_CACHE_DIR>/trial_term_mapper` index directory. `--mapper-version` can override the provenance label stored with generated mappings; otherwise the bundled `trial_term_mapper`/`document-tools` package version is used.

The equivalent Python call is:

```python
from document_tools.trial_condition_normalization import normalize_conditions

stats = normalize_conditions(conn, top_k=5, min_similarity=0.5)
```

## Manual CSV workflow

CSV export/import remains available for manual review, corrections, or externally generated mappings.

Export all distinct raw condition names:

```bash
poetry run document-tools-trial-normalization --export conditions.csv
```

The CSV columns are:

```text
name,ontology,term_id,term_name,score
```

Import mappings for the supplied names:

```bash
poetry run document-tools-trial-normalization \
  --import-csv mapped_conditions.csv \
  --mapper-version manual-review-2026-10
```

The import is atomic and scoped to condition names present in the CSV:

- mappings for supplied names are replaced;
- names omitted from the CSV keep their current mappings;
- a row with a condition name but blank ontology/term fields clears mappings for that name and records it as `no_match`;
- unknown raw condition names are rejected.

## Lookup by mapped ontology concept

```sql
SELECT DISTINCT c.nct_id, c.trial_version
FROM trial_condition AS c
JOIN trial_condition_normalization AS m ON m.condition_name = c.name
WHERE m.ontology = 'NCIT' AND m.term_id = 'NCIT:C4872';
```

## Search by raw or mapped condition names

`search_trials(conditions, ...)` resolves normalized labels back to their associated raw condition names and checks those names against the selected trial versions. Exact case-insensitive raw-name matching is also preserved.

```python
from document_tools.clients.clinical_trials import search_trials

trials = search_trials(conditions=["Melanoma", "Solid Tumor"], cutoff_date="2026-09-28", sync=False)
```

Because normalization is shared across trial versions, a mapping can be reused by every stored version containing the same raw condition name. The selected version must still contain that source condition name.

