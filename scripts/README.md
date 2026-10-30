# Repository maintenance scripts

The scripts in this directory are repository/admin utilities rather than the primary `document_tools` Python API. Most users only need the package APIs described in [`docs/usage.md`](../docs/usage.md).

## Routine operations

### Update current ClinicalTrials.gov records

After the ClinicalTrials.gov sync watermark has been initialized (for example by the historical import), discover trials updated since the saved watermark and store unseen dated versions:

```bash
poetry run python scripts/update_trials.py
```

Useful options are `--dry-run`, `--since YYYY-MM-DD` (recovery only; it cannot skip ahead of the saved watermark), and `--chunk-size`.

### Update shared trial-condition normalization

`load_trial_condition_normalizations.py` is a thin CLI wrapper around `document_tools.trial_condition_normalization`. Export raw condition names and import externally generated ontology mappings with:

```bash
poetry run python scripts/load_trial_condition_normalizations.py --export conditions.csv
poetry run python scripts/load_trial_condition_normalizations.py \
  --import-csv mapped_conditions.csv \
  --mapper-version ontology-index-v1
```

See [`docs/trial_condition_normalization.md`](../docs/trial_condition_normalization.md) for the CSV contract and update semantics. `rebuild_trial_condition_normalization.py` targets the old pre-0012 versioned normalization schema and is retained only for legacy databases; do not use it with the current shared table.

## Optional backfills

These are maintenance operations for historical or already-stored data. Most installations never need them.

| Script | Purpose | Documentation |
| --- | --- | --- |
| `build_trial_history.py` | Import historical ClinicalTrials.gov versions; repair historical terms | [`docs/backfills/trial_history.md`](../docs/backfills/trial_history.md) |
| `backfill_extracted_trial_conditions.py` | Add newer rule-extracted condition hints to stored trial versions | [`docs/backfills/trial_terms.md`](../docs/backfills/trial_terms.md) |
| `backfill_pubdate_search.py` | Populate/recompute normalized PubMed publication search dates | [`docs/backfills/pubmed_dates.md`](../docs/backfills/pubmed_dates.md) |
| `pmc_ftp_setup.py` | Legacy/deprecated PMC bulk archive download/extraction/backfill | [`docs/backfills/pmc.md`](../docs/backfills/pmc.md) |
| `recompute_article_representations.py` | Recompute stored PMC Markdown/text and PubMed abstract Markdown/text from stored XML | [`docs/backfills/article_representations.md`](../docs/backfills/article_representations.md) |

## Database transition utilities

`migrate_sqlite_to_postgres.py` copies supported legacy SQLite tables into the current PostgreSQL database. Supply one or more source files:

```bash
poetry run python scripts/migrate_sqlite_to_postgres.py \
  --articles-db /path/to/articles.sqlite \
  --trials-db /path/to/trials.sqlite \
  --aws-db /path/to/aws.sqlite \
  --batch-size 1000
```

This is distinct from the numbered PostgreSQL schema migrations in [`migrations/`](../migrations/README.md).

## Search diagnostics and benchmarks

`diagnose_trial_search.py` profiles the SQL stages used by the current `search_trials()` implementation without synchronizing ClinicalTrials.gov or modifying persistent rows:

```bash
poetry run python scripts/diagnose_trial_search.py
poetry run python scripts/diagnose_trial_search.py --skip-document-fetch
poetry run python scripts/diagnose_trial_search.py --analyze-stage normalized_conditions
```

It defaults to `scripts/melanoma_search_terms.txt`, cutoff `2026-09-28`, a 180-second statement timeout, and output `trial_search_diagnosis.json`. `--analyze-stage` executes the selected query an additional time with `EXPLAIN ANALYZE`. Other options include repeated `--status`, `--require-intervention`, `--statement-timeout-ms`, `--terms-file`, and `--output`.

`benchmark_trial_search_temp.py` is a standalone PostgreSQL search experiment using session-local temporary tables. It does not modify persistent trial data or synchronize ClinicalTrials.gov. See [`docs/benchmark_trial_search_temp.md`](../docs/benchmark_trial_search_temp.md).
