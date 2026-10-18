# Versioned clinical-trial conditions and drugs

`trial_condition` and `trial_drug` retain original term names for each `(nct_id, trial_version)` stored in `trial_document`. Both tables have `name`, `source` (`reported` / `derived`), and nullable `mesh_id` columns. They cascade-delete when a trial version is removed. Terms are replaced when that same trial version is reloaded, without affecting its other versions.

| Term | Reported source | Derived source |
| --- | --- | --- |
| Conditions | `protocolSection.conditionsModule.conditions` | `derivedSection.conditionBrowseModule.meshes` |
| Drugs | `protocolSection.armsInterventionsModule.interventions` with `type == 'DRUG'` | `derivedSection.interventionBrowseModule.meshes` |

Derived terms are direct MeSH matches, **not ancestors or inferred diagnoses**. Reported intervention types other than `DRUG` are excluded. Derived intervention MeSH terms do not provide an intervention-type association; they are stored as furnished by ClinicalTrials.gov. Keep the `source` column when interpreting results.

## Create tables

`connect()` automatically creates the tables on writable connections. For an existing database, you can also apply:

```bash
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0006_add_trial_terms.sql
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0007_add_trial_term_fallback.sql
```

## Backfill all existing historical versions

The history importer drops full JSON for older versions. The historical Hugging Face `conditions` and `interventions` tables contain `(nct_id, nct_version)` and can restore exact-version **reported** terms:

```bash
poetry install --with history
poetry run python scripts/build_trial_history.py \
  --backfill-terms --local-dir /path/to/clinical_trials_history \
  --batch-size 500
```

Omit `--local-dir` to download the three required groups (`core`, `conditions`, `interventions`) from the pinned Hugging Face revision `ea2b04c`. This only replaces `source='reported'` rows; it preserves all existing derived rows.

**MeSH limitation:** the historical `mesh_conditions` and `mesh_interventions` Parquet tables have `nct_id`, `mesh_id`, and `mesh_term` but **no `nct_version`**. They are per-trial annotations, not historical version annotations. Linking them to all versions would misrepresent their temporal provenance, so `--backfill-derived` is unsupported and fails immediately with a clear message. We do not include ancestors.

Recover version-specific derived MeSH only where retained API JSON is available:

```bash
poetry run python scripts/build_trial_history.py --backfill-json --batch-size 500
```

Combine with `--backfill-terms` when necessary, placing the JSON pass last. `--backfill-json` replaces both sources for the exact JSON version; `--backfill-terms` replaces only reported terms for matching historical versions. New live API loads continue to store derived terms with their MeSH IDs.

### Fill remaining gaps using existing trial versions (no HTTP requests)

After `--backfill-terms` and `--backfill-json`, use the fallback **only** for
otherwise unannotated, non-latest trial versions whose date is strictly later
than the maximum posted date in the pinned Hugging Face snapshot:

```bash
poetry run python scripts/build_trial_history.py --backfill-nearest
```

Each eligible JSON-less target version (with zero existing condition and drug terms) selects **the closest stored version by date**, regardless of whether the donor has any condition or drug rows. Earlier versions win exact distance ties. The same donor supplies reported and derived condition/drug terms (with MeSH IDs) where present. A legitimately empty donor results in no copied terms, not a search for a different donor. The provenance table still records that donor with `terms_copied = 0`, preventing repeated attempts. Historical versions covered by the pinned snapshot are never fallback targets. Historical HTTP fetching is **not attempted**.

The `trial_term_fallback` PostgreSQL table records **one row per backfilled
trial version**, containing `nct_id`, `trial_version`, `linked_from_nct_id`,
`linked_from_version`, `direction` (`previous`/`next`), four term-group counts,
`terms_copied`, and `created_at`. The term inserts and provenance are committed
together in a single transaction. Borrowed terms are **approximations**, not
verified terms from that historical version; in particular, a term borrowed
from a later donor might not yet have existed. No CSV is written. When a
full exact-version API record is subsequently reprocessed, its fallback
provenance is removed.

Run the exact-version historical and JSON backfills **before** this fallback. A full one-command run is:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --backfill-json --backfill-nearest \
  --batch-size 500
```

The default Hugging Face revision remains pinned to `ea2b04c` (the `--revision` argument is optional). When run alone, `--backfill-nearest` may need the pinned `core` Parquet files to determine the actual snapshot cutoff. Pass `--local-dir` pointing at the pinned dataset or `--history-cutoff` set to its verified maximum posted date to avoid a download.

## Extract terms

All unique disease terms, across all versions:

```sql
SELECT name, source, mesh_id, COUNT(DISTINCT nct_id) AS trials,
       COUNT(*) AS trial_versions
FROM trial_condition
GROUP BY name, source, mesh_id
ORDER BY source, name;
```

All unique drug terms:

```sql
SELECT name, source, mesh_id, COUNT(DISTINCT nct_id) AS trials,
       COUNT(*) AS trial_versions
FROM trial_drug
GROUP BY name, source, mesh_id
ORDER BY source, name;
```

Retrieve terms for the latest version of every trial:

```sql
WITH latest AS (
    SELECT DISTINCT ON (nct_id) nct_id, trial_version
    FROM trial_document
    ORDER BY nct_id, trial_version DESC
)
SELECT c.*
FROM trial_condition AS c
JOIN latest AS l USING (nct_id, trial_version)
ORDER BY c.nct_id, c.source, c.name;
```

For drug terms substitute `trial_drug` for `trial_condition`. For an as-of date, add `WHERE trial_version <= DATE '2025-12-31'` inside the `latest` CTE.


## Rebuild after an incorrect earlier fallback

The earlier broad fallback could borrow terms for historical versions that
already had exact reported terms. To discard all prior term rows and reprocess
correctly, use the **standalone** `reset_trial_terms.py --yes` script from the
repository root (back up your database first). Then run the three-phase term
backfill command above. This leaves all `trial_document` rows untouched.

The corrected nearest-version fallback only fills otherwise unannotated,
non-latest trial versions *after* the pinned snapshot's actual latest posting
date. It does not invent missing drug or derived term groups for historical
versions already covered by Hugging Face.

## Inspect borrowed versions

```sql
SELECT nct_id, trial_version, linked_from_version, direction,
       reported_conditions_copied, derived_conditions_copied,
       reported_drugs_copied, derived_drugs_copied, terms_copied
FROM trial_term_fallback
ORDER BY nct_id, trial_version;
```

To exclude inferred terms from a verified historical analysis:

```sql
SELECT c.*
FROM trial_condition AS c
WHERE NOT EXISTS (
    SELECT 1 FROM trial_term_fallback AS inferred
    WHERE inferred.nct_id = c.nct_id
      AND inferred.trial_version = c.trial_version
);
```

Apply migrations `0007_add_trial_term_fallback.sql` and `0008_allow_empty_trial_term_fallback.sql` before running the fallback.
Existing borrowed term rows are not automatically reconstructed as provenance;
if a previous CSV-based fallback was run, reset the term tables and rerun the
three phases to populate this table accurately.
