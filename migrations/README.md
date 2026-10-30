# Database migrations

This directory contains **PostgreSQL schema upgrades for existing databases**. New databases created by the current Python package create the current schema directly and normally do not run the historical numbered migrations. Data backfills are documented separately under [`docs/backfills/`](../docs/backfills/README.md).

Run SQL migrations against PostgreSQL from the repository root. Apply **all
applicable, unapplied migrations in numeric order**, including index-only
migrations. Do not run `.down.sql` files unless you intend to roll back a migration.

```bash
export DOCUMENT_TOOLS_DATABASE_URL='postgresql://user:password@host/document_tools'
```

The project has no migration-history table or automatic migration runner, so
keep track of which files were applied. Back up your database before changes
that remove data.

## Migration reference

| Migration | Change | Required for |
| --- | --- | --- |
| `0002_replace_bioc_with_md.sql` | Replaces old BioC columns with Markdown storage | Older article schemas |
| `0003_add_crossref_abstracts.sql` | Adds DOI-keyed Crossref abstract storage | Crossref abstracts |
| `0004_index_normalized_metadata_dois.sql` | Normalizes stored DOIs and adds a lookup index | Direct DOI lookups |
| `0005_add_pubmed_doi_misses.sql` | Tracks negative PubMed DOI lookups | PubMed miss cache |
| `0006_add_trial_terms.sql` | Adds versioned condition and drug tables | Trial terms |
| `0007_add_trial_term_fallback.sql` | Records provenance for terms borrowed from another trial version | Nearest-version fallback |
| `0008_allow_empty_trial_term_fallback.sql` | Allows fallback provenance with zero copied terms | Legitimately empty donor versions |
| `0009_add_trial_condition_normalization.sql` | Creates the **final** versioned normalization table and ontology-ID lookup index | Condition normalization |
| `0010_index_trial_condition_normalization_name.sql` | Indexes original condition names for mapping reuse during ingestion | Required for trial condition normalization deployments |
| `0011_index_trial_condition_lookup_names.sql` | Adds case-insensitive indexes on raw and normalized condition names | Existing versioned normalization deployments |
| `0012_unversion_trial_condition_normalization.sql` | Moves deduplicated condition-to-ontology mappings to a global table and retains the versioned table as a backup | Shared normalization and faster condition searches |
| `0013_allow_extracted_trial_conditions.sql` | Allows eligibility-text conditions to be stored with `source=extracted` | Rule-based broad candidate retrieval |

## Enable eligibility-text condition extraction (`0013`)

After migration 0012 has completed, run 0013 to permit `source=extracted` for
conditions (but not drugs). Backfill existing versions with
`scripts/backfill_extracted_trial_conditions.py`, described in
`docs/backfills/trial_terms.md`. Do not run 0013 concurrently with the 0012 conversion.

## Upgrading normalization to shared mappings (`0012`)

Apply the new migration after `0009`-`0011`. It retains the legacy versioned
normalization table for verification and rollback; that table may be very large. The new table is independent
of trial versions and does not require re-normalization. Pause trial ingestion
before applying it, and do not run it more than once. The full data conversion
is performed transactionally; allow time and temporary disk space for sorting.

```bash
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0012_unversion_trial_condition_normalization.sql
```

After migration, the current shared-table behavior is described in `docs/trial_condition_normalization.md`. Keep the renamed `trial_condition_normalization_versioned` table until you have validated the converted mappings and current searches; dropping it is an explicit, irreversible cleanup step unless you have a backup.

## Validate shared normalization after `0012`

Before dropping the retained versioned table, compare distinct mapping identities and run representative searches:

```sql
SELECT COUNT(*) AS shared_mappings
FROM trial_condition_normalization;

SELECT COUNT(*) AS legacy_distinct_mappings
FROM (
    SELECT DISTINCT condition_name, ontology, term_id
    FROM trial_condition_normalization_versioned
) AS mappings;
```

The counts should match unless the legacy data contained duplicate identities that were intentionally collapsed by the shared primary key. Once validation is complete and rollback to the pre-0012 table is no longer required, storage can be reclaimed explicitly with:

```sql
DROP TABLE trial_condition_normalization_versioned;
```

Do not drop that table if you may need `0012_unversion_trial_condition_normalization.down.sql`; the down migration depends on it.

## Already applied `0009`? Run `0010` and `0011`

Both `0010` and `0011` are **required migration steps**, even though they
only add indexes and do not change table contents. They are part of the historical
versioned-normalization upgrade sequence; migration `0012` then creates the current
shared normalization table and its global lookup indexes.

If you have already applied `0009`, run these next, in order:

```bash
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0010_index_trial_condition_normalization_name.sql

psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0011_index_trial_condition_lookup_names.sql
```

Both migrations use `CREATE INDEX IF NOT EXISTS`, so an index already created
by `document_tools.clients.clinical_trials.connect(read_only=False)` is left
unchanged. Apply the migration files anyway to keep the deployment sequence
consistent. Because the project has no migration-history table, record
successful applications yourself.

**Operational note:** With tens of millions of normalization rows, creating
an index for the first time can take substantial time and can block concurrent
writes. Run these during a suitable maintenance window if trial ingestion is
active.

## Legacy SQLite data migration

The numbered SQL files upgrade PostgreSQL schemas; they do not copy old SQLite data. If you still have pre-PostgreSQL document-tools caches/databases, `scripts/migrate_sqlite_to_postgres.py` is the separate one-time data-copy utility. See [`scripts/README.md`](../scripts/README.md) for its command-line interface.

## Applying earlier migrations

For an existing database, apply **every outstanding migration relevant to
its enabled features, in numeric order**. Index-only migrations are part of
the required sequence, not optional tuning steps.

For example, if `0006`–`0008` were already applied and you are adding
condition normalization for the first time, apply `0009`, then `0010`, then
`0011`:

```bash
for migration in \
  migrations/0009_add_trial_condition_normalization.sql \
  migrations/0010_index_trial_condition_normalization_name.sql \
  migrations/0011_index_trial_condition_lookup_names.sql; do
  psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
    --file="$migration" || exit 1
done
```

The *original versioned* normalization schema in `0009` has no `condition_source`,
`condition_mesh_id`, or `ontology_source` column. Intermediate normalization
schema drafts were consolidated; `0010` and `0011` are required **index-only**
migrations. See `docs/trial_condition_normalization.md` for usage.

## New databases

Initialize the article tables when creating a new database:

```bash
createdb document_tools
python -c 'from document_tools.db.articles import init_tables; init_tables()'
```

The current trial database initialization (`connect(read_only=False)`) creates
the trial tables and indexes, including normalization storage. Numbered SQL
migrations are primarily for upgrading existing databases; when using that
migration workflow, do not skip index-only files. New installs may create
shared normalization directly from updated Python code; do not run the 0012
versioned-table conversion unless the legacy versioned table exists.

## Rollbacks and data loss

Where provided, run `.down.sql` migrations in reverse order **only** for changes
you intend to undo. Rolling back `0003` deletes cached Crossref records.
Rolling back `0002` drops stored Markdown and recreates empty BioC columns;
it cannot restore deleted BioC values. Restore from a backup when necessary.

Migration `0004` lowercases and trims DOI values and removes common DOI
prefixes. Its down migration removes the index but cannot restore the original
formatting. It preserves multiple PMIDs for the same DOI; the index is
nonunique.

## Verify trial-condition lookups

The fast tests use an in-memory database adapter and require no PostgreSQL or
network access. The live integration tests connect **read-only** to the
configured PostgreSQL database, use existing trial/version data without
modifying it, and skip when the database is unavailable. They independently
exercise lookup by the reported condition name and by its normalized ontology
name (excluding an identical raw-name match in the latter case).

```bash
poetry run pytest tests/clinical_trials/test_trial_search.py -q
poetry run pytest tests/clinical_trials/test_trial_search_live.py -q
```

Set `DOCUMENT_TOOLS_DATABASE_URL` to your populated database to run the live
integration checks after the current shared-normalization schema (`0012`, plus `0013` if extracted conditions are used) is in place.
