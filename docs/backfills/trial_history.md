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

The importer needs enough disk space for the historical Parquet files and DuckDB temporary data, plus sufficient PostgreSQL storage for the versioned documents. Existing databases must be on the required schema before importing. Schema upgrades are documented separately in [`../../migrations/README.md`](../../migrations/README.md); do not use this backfill guide as a migration checklist.

Back up an existing database before bulk imports, especially before using `--rebuild-existing`.

## Import all historical trial versions

```bash
poetry run python scripts/build_trial_history.py \
  --batch-size 500
```

The script downloads these Parquet groups from the pinned dataset revision: `core`, `conditions`, `locations`, `interventions`, `arm_groups`, `intervention_arm_links`, and `id_aliases`. It uses DuckDB to reconstruct historical trial records, converts them to Markdown, and writes the results to PostgreSQL.

By default, **already-stored `(nct_id, trial_version)` pairs are skipped**. New historical versions are inserted without replacing existing versions. The importer also loads NCT ID aliases, stores the current extracted term set for imported versions (reported conditions/drugs plus rule-extracted condition hints; the historical snapshot does not provide version-specific derived MeSH), retains full JSON for the latest historical version of each trial where applicable, and sets the ClinicalTrials.gov synchronization watermark to the newest date in the imported snapshot.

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
  --batch-size 500
```

Use a smaller `--batch-size` if memory is constrained. `--workers` controls parallel Markdown rendering only with `--rebuild-existing`, not the normal incremental import.

## Backfill condition and drug terms for versions already in the database

If `trial_document` was populated before the `trial_condition` and `trial_drug` tables existed, you **do not need to re-import the documents**. Extract the exact-version reported conditions and DRUG interventions from the same pinned historical snapshot:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --batch-size 500
```

This reads only `core`, `conditions`, and `interventions` from commit `ea2b04c`. It replaces **only** `source='reported'` rows for versions already stored in `trial_document`; derived rows from retained API JSON are preserved. It does not request any historical trial from ClinicalTrials.gov.

**Historical MeSH limitation:** `mesh_conditions` and `mesh_interventions` exist in the pinned snapshot but are **keyed by `nct_id` only**, not `(nct_id, nct_version)`. They cannot be used to recover exact derived MeSH terms for historical versions. They are intentionally *not* included in the historical version importer. `--backfill-derived` now raises an explanatory error instead of assigning the same trial-level MeSH terms to different historical versions. The dataset's MeSH ancestor tables are also excluded.

To re-extract the full current term set from versions that still retain their original API JSON (reported and derived terms plus rule-extracted condition hints), run:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-json --batch-size 500
```

For a full term backfill:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --backfill-json --backfill-nearest --batch-size 500
```

The reported historical terms remain version-specific. Derived MeSH terms are version-specific **only where actual API JSON was retained** (or are identifiable as approximations via `trial_term_fallback`). Rule-extracted condition hints are regenerated only when enough text/title information is available from the reconstructed or retained record. The `trial_drug` derived terms from API JSON refer to intervention MeSH annotations and are not independently verified to map only to interventions classified `DRUG`.

### Rebuild term rows after an incorrect earlier fallback

There is no bundled term-reset helper. If an older fallback populated incorrect borrowed terms and you need a complete term rebuild, back up PostgreSQL first and explicitly clear only the term/provenance tables:

```sql
BEGIN;
TRUNCATE TABLE trial_term_fallback, trial_condition, trial_drug;
COMMIT;
```

This leaves `trial_document` and its stored JSON untouched. Then run `--backfill-terms`, `--backfill-json`, and `--backfill-nearest` as described below. This is destructive maintenance and is unnecessary for normal imports.

### Fill only uncovered post-snapshot trial versions

After exact historical and retained-JSON backfills, run:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-nearest
```

The command uses the **maximum posted date from the pinned Hugging Face
snapshot (`ea2b04c`)** as a strict cutoff. If needed, it reads/downloads only
the `core` Parquet group from that fixed revision to determine the cutoff;
it never uses the ClinicalTrials.gov historical website endpoints. For a
purely local operation, supply the exact cutoff and avoid the download:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-nearest \
  --history-cutoff YYYY-MM-DD
```

**Do not guess the cutoff.** Obtain it from the historical snapshot being used,
or omit `--history-cutoff` so the script calculates it from the pinned dataset.
You can also set `--local-dir` to a local copy of that same pinned snapshot.

Only versions meeting **all** of these criteria are eligible:

- Their `trial_version` is **after** the historical snapshot's maximum posted date.
- A newer version of the same trial is stored (so the target is not latest).
- Their own JSON is absent.
- **No reported/derived condition rows and no drug rows exist for that exact version. Existing `source='extracted'` condition hints do not block fallback.**

Each eligible version selects **the nearest stored version in calendar days**, not the nearest version with terms. Ties prefer the earlier version. Conditions and drugs, when present, come from this single donor without mixing versions. If that donor legitimately has zero terms, no rows are inserted into the term tables, but `trial_term_fallback` still records the donor and zero copied terms. The fallback never applies to versions covered by the pinned historical dataset, which retain terms linked to their exact version. Borrowed terms are approximations, not verified terms for that historical date. Apply migration `0008_allow_empty_trial_term_fallback.sql` before rerunning the fallback.

For an existing history database whose term tables were empty or deliberately cleared, run all three repair phases:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --backfill-json --backfill-nearest \
  --batch-size 500
```

When combined with `--backfill-terms`, the script reuses the same pinned
snapshot to determine the cutoff. If you deliberately cleared the term tables before rebuilding, **all three phases are required** to reconstruct the available exact and fallback term data.
The provenance table is populated transactionally alongside copied terms.
No CSV is produced.

## Rebuild previously imported history (destructive)

Only if you explicitly intend to replace all stored trial versions **on or before the pinned snapshot's latest historical date**, run:

```bash
poetry run python scripts/build_trial_history.py \
  --rebuild-existing \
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
- **Populate/repair term tables on existing history:** `--backfill-terms`, followed by `--backfill-json` and optionally `--backfill-nearest` for remaining post-snapshot gaps (tracked in PostgreSQL).
- **Recreate stored historical documents:** `--rebuild-existing`, which deletes and replaces historical rows within the snapshot's date range.
- **Dataset reproducibility:** `--revision` defaults to the unchanged commit `ea2b04c`, never the dataset's floating `main` revision.

### Inspect borrowed-term provenance

```sql
SELECT nct_id, trial_version, linked_from_nct_id, linked_from_version,
       direction, terms_copied, created_at
FROM trial_term_fallback
ORDER BY nct_id, trial_version;
```

Borrowed terms cannot prove which terms actually existed at the target date.
The provenance record identifies the target as inferred so it can be excluded
from historical change analyses. Fallbacks created before provenance tracking are not retroactively registered in `trial_term_fallback`; if they must be corrected, clear/rebuild the affected term data as described above.
