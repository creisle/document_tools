# Database migrations

These SQL files update the PostgreSQL schema. Run commands from the package root
with `psql` installed and a database user allowed to change the schema.

Set the database connection, or omit this to use `postgresql://localhost/document_tools`:

```bash
export DOCUMENT_TOOLS_DATABASE_URL='postgresql://user:password@host/document_tools'
```

## Apply migrations

For an existing database, apply the migrations you have not yet run, in numeric
order. Exclude files ending in `.down.sql`.

```bash
psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0002_replace_bioc_with_md.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0003_add_crossref_abstracts.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0004_index_normalized_metadata_dois.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0005_add_pubmed_doi_misses.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0006_add_trial_terms.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0007_add_trial_term_fallback.sql
```

`ON_ERROR_STOP` stops execution on the first SQL error. Migration 0002 contains
its own transaction; migration 0003 consists of one atomic table-creation statement.
There is no migration-history table or automatic migration runner, so record
which files you apply. Review each migration and back up the database before
running changes that remove stored data.

| Migration | Change |
| --- | --- |
| `0002_replace_bioc_with_md.sql` | Adds Markdown storage and drops the old BioC columns. Existing article tables must already exist. |
| `0003_add_crossref_abstracts.sql` | Creates DOI-keyed Crossref abstract storage. |
| `0004_index_normalized_metadata_dois.sql` | Normalizes existing metadata DOIs and adds a DOI index for direct equality lookups. |
| `0005_add_pubmed_doi_misses.sql` | Adds per-DOI negative PubMed lookups with a check timestamp. |
| `0006_add_trial_terms.sql` | Adds version-specific reported/derived conditions and drugs, keyed to `trial_document`. |
| `0007_add_trial_term_fallback.sql` | Stores one donor-version provenance record for each version backfilled with inferred terms. |

Migration 0005 adds an expiring cache for confirmed PubMed DOI misses. Its down
migration removes only these negative lookup records. New databases create the
table during normal metadata schema initialization.

## New databases

Create the database first, then initialize the current article schema:

```bash
createdb document_tools
python -c 'from document_tools.db.articles import init_tables; init_tables()'
```

For another database name or host, create it using your PostgreSQL administration
tools and set `DOCUMENT_TOOLS_DATABASE_URL` before initialization. Current schema
initialization creates the Crossref table; these historical migrations are not
needed for a new database.

## Roll back

Apply the corresponding `.down.sql` files in reverse order, only for migrations
you intend to undo:

```bash
psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0003_add_crossref_abstracts.down.sql

psql --dbname="${DOCUMENT_TOOLS_DATABASE_URL:-postgresql://localhost/document_tools}" \
  --set=ON_ERROR_STOP=1 --file=migrations/0002_replace_bioc_with_md.down.sql
```

Rolling back 0003 deletes all cached Crossref records. Rolling back 0002 drops
stored Markdown and recreates empty BioC columns; it does not restore the BioC
values removed by the forward migration. Restore a backup if those values are
needed. Use a package version compatible with the schema you roll back to.

Migration 0004 must be run once before using direct DOI lookups against an existing
database. It lowercases and trims DOIs and strips `doi:`/resolver URL prefixes.
New metadata writes normalize DOIs in Python. The regex is used only during this
one-time migration, never during lookups. Normalization preserves multiple PMIDs
for one DOI; the index is deliberately nonunique. Its down migration removes the
index but cannot restore original DOI casing or prefixes.

| `0008_allow_empty_trial_term_fallback.sql` | Permit zero-term nearest-neighbor donors while retaining a provenance record (down migration rejects rollback while zero-term records exist). |
