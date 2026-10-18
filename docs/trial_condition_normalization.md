# Shared condition ontology normalization

`trial_condition` remains version-specific: `(nct_id, trial_version, name, source)`
records which condition names a trial reported or derived at that point in time.
`trial_condition_normalization` now stores reusable mappings **once per original
condition name**, independently of trial IDs and versions.

| Column | Purpose |
| --- | --- |
| `condition_name` | Exact name as stored in `trial_condition.name` |
| `ontology` | Source ontology, e.g. NCIT or MONDO |
| `term_id`, `term_name` | Concept ID and label |
| `score`, `mapper_version`, `mapped_at` | Optional normalization metadata |

The primary key is `(condition_name, ontology, term_id)`; a condition can have
multiple ontology matches. The table has indexes for `LOWER(term_name)` and
`(ontology, term_id)`. There is no `nct_id`, `trial_version`, or foreign key to
`trial_document`. Replacing or deleting individual trial versions no longer
copies, deletes, or modifies these mappings.

## Upgrade existing databases

Apply migrations 0009-0011 first, if not already applied. Stop concurrent trial
ingestion and run 0012 **once** after backing up the database:

```bash
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0012_unversion_trial_condition_normalization.sql
```

The migration renames the original `trial_condition_normalization` table to
`trial_condition_normalization_versioned`, then creates and populates the new
shared table, retaining one row for each distinct `(condition_name, ontology,
term_id)`. Where historical copies disagree on score, label, or mapper metadata,
it keeps the most recently mapped row (`mapped_at DESC`, then most recent trial
version and NCT ID as tiebreakers). All distinct ontology term IDs are retained.
The legacy table remains intact, including its historical relationships.

The backfill reads roughly 28 million normalization records in a single
transaction on the current dataset; it may be slow, require temporary disk
space, and block trial ingestion. Allow enough storage for both tables and
sorting. The migration does not automatically delete the legacy table.

Verify the identity counts after upgrading:

```sql
SELECT COUNT(*) AS new_rows FROM trial_condition_normalization;
SELECT COUNT(*) AS distinct_old_identities
FROM (
    SELECT DISTINCT condition_name, ontology, term_id
    FROM trial_condition_normalization_versioned
) AS old;
```

These counts should agree. The actual trial search results may change where a
condition lacked a normalization in a particular historical version: mappings
are now shared by name, so those versions can inherit the known mapping.
Check representative searches before dropping the legacy table.

Once satisfied, you can reclaim space explicitly:

```sql
DROP TABLE trial_condition_normalization_versioned;
```

**Do not drop the legacy table if you need rollback.** The optional
`0012_unversion_trial_condition_normalization.down.sql` restores the old schema
by discarding the new table; mappings created after the upgrade would be lost.

## Normalize and import

```bash
poetry run python scripts/load_trial_condition_normalizations.py --export conditions_to_map.csv
# Fill in ontology, term_id, term_name, score for each source condition.
poetry run python scripts/load_trial_condition_normalizations.py \
  --import-csv mapped_conditions.csv --mapper-version ontology-index-v1
```

CSV columns are `name,ontology,term_id,term_name,score`. The import replaces
existing shared mappings only for the supplied names, without updating any
trial/version rows. An unmapped row with empty ontology/term fields clears
previous mappings for its name. Unknown raw condition names are rejected.
Names not mentioned in the CSV retain their existing mappings.

Newly synced trial versions automatically share any existing mapping for their
original condition name. Names not previously mapped remain unmapped until
normalization is imported.

## Lookup by mapped ontology concept

```sql
SELECT DISTINCT c.nct_id, c.trial_version
FROM trial_condition AS c
JOIN trial_condition_normalization AS m ON m.condition_name = c.name
WHERE m.ontology = 'NCIT' AND m.term_id = 'NCIT:C4872';
```

## Search by raw or mapped condition names

`search_trials(conditions, ...)` first chooses one version per NCT ID (latest
before the cutoff when supplied), filters status/intervention metadata, then
resolves ontology label matches to the associated raw `condition_name`s. It
checks those raw names against the selected versions using `trial_condition`.
It returns a lightweight DataFrame with `nct_id`, `trial_version`,
`overall_status`, `intervention_type`, `age`, and `sex`, without full documents.
Exact case-insensitive string matching is preserved. Set `sync=False` for a
read-only, database-only search.

```python
from document_tools.clients.clinical_trials import search_trials

trials = search_trials(conditions=["Melanoma", "Solid Tumor"], cutoff_date="2026-09-28", sync=False)
```

Because normalization is shared across trial versions, this is a deliberate
semantic change from older reports with incomplete per-version mappings. The
search still requires the selected trial version to contain the source
condition name; matches in a different trial version are not carried over.

The included `scripts/benchmark_trial_search_temp.py` now resolves shared
mappings and benchmarks the combined raw condition lookup. It does not alter
persistent trial data.
