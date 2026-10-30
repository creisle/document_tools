# Shared condition ontology normalization

`document_tools` stores and searches normalized clinical-trial condition mappings, but it does **not** perform the ontology normalization itself. The mapping step is implemented in the separate [`trial_term_mapper`](https://github.com/creisle/trial_term_mapper) repository.

`trial_term_mapper` uses local embedding models and ontology indexes to map trial disease terms to standardized ontology concepts. `document_tools` provides the database-side integration in `document_tools.trial_condition_normalization`: exporting raw condition names, importing the resulting mappings, storing them once per original condition name, and using them during trial search. `scripts/load_trial_condition_normalizations.py` is only a command-line wrapper around that package API.

`trial_condition` remains version-specific: `(nct_id, trial_version, name, source)` records which condition names a trial reported, derived, or extracted at that point in time. `trial_condition_normalization` stores reusable ontology mappings **once per original condition name**, independently of trial IDs and versions.

| Column | Purpose |
| --- | --- |
| `condition_name` | Exact name as stored in `trial_condition.name` |
| `ontology` | Source ontology, for example NCIT, MONDO, or another ontology indexed by `trial_term_mapper` |
| `term_id`, `term_name` | Concept ID and preferred label |
| `score`, `mapper_version`, `mapped_at` | Optional normalization metadata |

The primary key is `(condition_name, ontology, term_id)`; a condition can have multiple ontology matches. There is no `nct_id` or `trial_version` in the normalization table. Newly synced trial versions automatically share any existing mapping for the same original condition name.

Existing databases created before the shared normalization schema should follow the one-time upgrade instructions in [`../migrations/README.md`](../migrations/README.md). Normal use does not require running migrations manually on a new database.

## Programmatic API

The reusable import/export functionality is part of the package, not the scripts directory:

```python
from document_tools.trial_condition_normalization import (
    export_conditions,
    import_mappings,
    parse_mappings,
)
```

The script examples below are convenience CLI wrappers around these functions.

## Updating normalization

Update normalization when newly ingested trials introduce condition names that have not yet been mapped, or when the ontology/model/index used by `trial_term_mapper` changes.

The workflow is:

1. export condition names from `document_tools`;
2. normalize those names with [`trial_term_mapper`](https://github.com/creisle/trial_term_mapper);
3. import the resulting mappings back into `document_tools`.

### 1. Export condition names

Export the distinct condition names currently stored in `trial_condition`:

```bash
poetry run python scripts/load_trial_condition_normalizations.py \
  --export conditions_to_map.csv
```

The CSV columns are:

```text
name,ontology,term_id,term_name,score
```

The export contains all distinct raw names. To identify only names that currently have no stored ontology mapping:

```sql
SELECT DISTINCT c.name
FROM trial_condition AS c
WHERE NOT EXISTS (
    SELECT 1
    FROM trial_condition_normalization AS n
    WHERE n.condition_name = c.name
)
ORDER BY c.name;
```

### 2. Normalize with `trial_term_mapper`

Use the [`trial_term_mapper`](https://github.com/creisle/trial_term_mapper) repository to generate ontology matches for the exported names. Follow that repository's setup and index-building instructions; it owns the SapBERT/ontology mapping implementation and its model/index dependencies.

For import into `document_tools`, produce rows with these fields:

```text
name,ontology,term_id,term_name,score
```

A single raw condition may have multiple rows when multiple ontology concepts are retained. An unmapped condition can be represented by its `name` with blank ontology/term fields.

### 3. Import mappings

Import only the names you want to add or replace:

```bash
poetry run python scripts/load_trial_condition_normalizations.py \
  --import-csv mapped_conditions.csv \
  --mapper-version <trial-term-mapper-version>
```

The import is atomic and scoped to the condition names present in the CSV:

- mappings for supplied names are replaced with the imported mappings;
- names omitted from the CSV keep their existing mappings;
- a row with a condition name but blank ontology/term fields clears existing mappings for that name;
- unknown raw condition names are rejected.

`--mapper-version` should identify the `trial_term_mapper` package/index version used to produce the mappings so that the stored provenance reflects the normalization run.

Newly synced trial versions automatically reuse mappings already stored for the same raw condition name, so they do not require re-normalization unless they introduce new names.

To intentionally refresh the complete normalization set after changing the mapper or ontology index, export all names, normalize the full export with `trial_term_mapper`, and import the complete result with the new mapper version.

> **Legacy script:** `scripts/rebuild_trial_condition_normalization.py` imports `trial_term_mapper` directly, but it targets the older version-specific normalization schema. Do not use it with the current shared `trial_condition_normalization` table introduced by migration `0012`. The supported current workflow is export → normalize in `trial_term_mapper` → import.

## Lookup by mapped ontology concept

```sql
SELECT DISTINCT c.nct_id, c.trial_version
FROM trial_condition AS c
JOIN trial_condition_normalization AS m ON m.condition_name = c.name
WHERE m.ontology = 'NCIT' AND m.term_id = 'NCIT:C4872';
```

## Search by raw or mapped condition names

`search_trials(conditions, ...)` first chooses one version per NCT ID (latest before the cutoff when supplied), filters status/intervention metadata, then resolves ontology label matches to the associated raw `condition_name`s. It checks those raw names against the selected versions using `trial_condition`. It returns a lightweight DataFrame with `nct_id`, `trial_version`, `overall_status`, `intervention_type`, `age`, and `sex`, without full documents. Exact case-insensitive string matching is preserved. Set `sync=False` for a read-only, database-only search.

```python
from document_tools.clients.clinical_trials import search_trials

trials = search_trials(conditions=["Melanoma", "Solid Tumor"], cutoff_date="2026-09-28", sync=False)
```

Because normalization is shared across trial versions, a mapping known for a raw condition name can be reused by every stored version containing that same name. The selected trial version must still contain the source condition name; a match present only in another version is not carried over.
