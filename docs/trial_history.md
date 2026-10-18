# Backfill historical ClinicalTrials.gov records

Use `scripts/build_trial_history.py` to import historical ClinicalTrials.gov versions from the Hugging Face dataset [`anamnesis-data/clinical_trials_history`](https://huggingface.co/datasets/anamnesis-data/clinical_trials_history) into the existing PostgreSQL `trial_document` table. Versions are identified by `(nct_id, trial_version)`, where `trial_version` is the historical last-update-posted date.

**Pinned dataset revision: `ea2b04c`.** This is the previously used commit. Keep this exact revision for reproducibility; do not substitute the dataset's current `main` revision.

## Prerequisites

Run commands from the `document_tools` repository root. Configure PostgreSQL and install the optional history dependencies:

```bash
poetry install --with history
export DOCUMENT_TOOLS_DATABASE_URL='postgresql://user:password@host/document_tools'
```

The history dataset requires Hugging Face access. If needed, request access on the dataset page, then authenticate:

```bash
poetry run hf auth login
```

The importer needs enough disk space for the historical Parquet files and DuckDB temporary data, plus sufficient PostgreSQL storage for the versioned documents. For an existing database, apply any outstanding migrations before importing; the condition/drug term tables are added by:

```bash
psql --dbname="$DOCUMENT_TOOLS_DATABASE_URL" --set=ON_ERROR_STOP=1 \
  --file=migrations/0006_add_trial_terms.sql
```

Back up an existing database before bulk imports, especially before using `--rebuild-existing`.

## Import all historical trial versions

```bash
poetry run python scripts/build_trial_history.py \
  --revision ea2b04c \
  --batch-size 500
```

The script downloads these Parquet groups from the pinned dataset revision: `core`, `conditions`, `locations`, `interventions`, `arm_groups`, `intervention_arm_links`, and `id_aliases`. It uses DuckDB to reconstruct historical trial records, converts them to Markdown, and writes the results to PostgreSQL.

By default, **already-stored `(nct_id, trial_version)` pairs are skipped**. New historical versions are inserted without replacing existing versions. The importer also loads NCT ID aliases, stores reported condition terms and drug interventions for imported versions, retains full JSON for the latest historical version of each trial where applicable, and sets the ClinicalTrials.gov synchronization watermark to the newest date in the imported snapshot.

A repeated default import is therefore incremental with respect to trial-version keys. It does not rerender or repair versions that already exist.

### Optional: use a downloaded snapshot

To avoid downloading the dataset again, use an existing local snapshot from **the same pinned revision**:

```bash
poetry run python scripts/build_trial_history.py \
  --local-dir /path/to/clinical_trials_history \
  --batch-size 500
```

The local directory must contain the Parquet group directories named above, each holding `*.parquet` files. **`--local-dir` bypasses Hugging Face revision selection**: verify that your local files were downloaded from `ea2b04c`, since `--revision` does not validate a local snapshot.

### Performance settings

The importer uses DuckDB and batches PostgreSQL writes. Configure resource limits when needed:

```bash
export DUCKDB_MEMORY_LIMIT=32GB
export DUCKDB_THREADS=4
export DUCKDB_TEMP_DIRECTORY=/path/with/free/disk/space

poetry run python scripts/build_trial_history.py \
  --revision ea2b04c \
  --batch-size 500
```

Use a smaller `--batch-size` if memory is constrained. `--workers` controls parallel Markdown rendering only with `--rebuild-existing`, not the normal incremental import.

## Backfill condition and drug terms for versions already in the database

If `trial_document` was populated before the `trial_condition` and `trial_drug` tables existed, you **do not need to re-import the documents**. Extract reported conditions and reported DRUG interventions from the same pinned historical snapshot instead:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms \
  --revision ea2b04c \
  --batch-size 500
```

This reads only `core`, `conditions`, and `interventions` from Hugging Face. It updates term rows only for trial versions that already exist in `trial_document`, preserving their documents and any previously stored derived terms. It does not query today's ClinicalTrials.gov API.

To extract both reported and derived terms from trial versions whose original ClinicalTrials.gov JSON is still present in PostgreSQL:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-json \
  --batch-size 500
```

You can also combine the operations in one run; historical reported terms are processed first, then retained JSON:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --backfill-json \
  --revision ea2b04c \
  --batch-size 500
```

Each term table preserves `nct_id`, `trial_version`, `name`, `source` (`reported` or `derived`), and `mesh_id` (nullable). The historical Parquet data supports **reported** conditions and DRUG interventions, but does not contain the ClinicalTrials.gov `derivedSection` MeSH browse terms. Derived terms for old versions cannot be recovered unless the corresponding original API JSON has been retained. Do not attribute current MeSH annotations to older trial versions.

## Rebuild previously imported history (destructive)

Only if you explicitly intend to replace all stored trial versions **on or before the pinned snapshot's latest historical date**, run:

```bash
poetry run python scripts/build_trial_history.py \
  --rebuild-existing \
  --revision ea2b04c \
  --batch-size 500 \
  --workers 4
```

**Warning:** This deletes the covered historical `trial_document` rows before reconstructing them. Cascading deletes also remove their stored condition/drug terms. Trial versions newer than the dataset's maximum date are preserved. This is not necessary to populate the new term tables; prefer `--backfill-terms` for that purpose.

## Verify the import

```sql
-- Number of stored trials and trial versions.
SELECT COUNT(DISTINCT nct_id) AS trials,
       COUNT(*) AS versions,
       MIN(trial_version) AS first_version,
       MAX(trial_version) AS last_version
FROM trial_document;

-- Reported and derived condition coverage.
SELECT source, COUNT(*) AS term_rows,
       COUNT(DISTINCT nct_id) AS trials
FROM trial_condition
GROUP BY source ORDER BY source;

-- Reported and derived drug coverage.
SELECT source, COUNT(*) AS term_rows,
       COUNT(DISTINCT nct_id) AS trials
FROM trial_drug
GROUP BY source ORDER BY source;

-- Distinct disease terms across all trial versions.
SELECT DISTINCT name, source, mesh_id
FROM trial_condition
ORDER BY name, source, mesh_id;

-- Distinct drug terms across all trial versions.
SELECT DISTINCT name, source, mesh_id
FROM trial_drug
ORDER BY name, source, mesh_id;
```

### Important distinctions

- **Import all history:** default command, which reconstructs Markdown and inserts missing trial versions.
- **Populate new term tables on existing history:** `--backfill-terms`, optionally followed by `--backfill-json`.
- **Recreate stored historical documents:** `--rebuild-existing`, which deletes and replaces historical rows within the snapshot's date range.
- **Dataset reproducibility:** every Hugging Face download command above explicitly specifies `--revision ea2b04c` and does not move to the latest dataset revision.
