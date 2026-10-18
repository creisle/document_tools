# Benchmark search after shared normalization migration

This benchmark is separate from production `search_trials()`. It assumes
migration `0012_unversion_trial_condition_normalization.sql` has been applied.

From the repository root:

```bash
poetry run python scripts/benchmark_trial_search_temp.py
```

The benchmark uses the included 886-term melanoma vocabulary and cutoff
`2026-09-28`. It creates, indexes, and analyzes a candidate-version table
**only in its PostgreSQL session**. It then resolves normalized ontology
labels through the shared `trial_condition_normalization` table, combines their
raw names with the original search names, and runs a **single** version-scoped
condition query against `trial_condition`. The script prints the estimated plan
and records stage timings and match counts in `trial_temp_search_benchmark.json`.

Previous baseline: 24,493 matches. A changed count may be expected because
shared mappings now apply to all trial versions with an identical raw name,
not only versions containing previously materialized normalization rows.

Options: `--conditions-file`, `--cutoff`, `--status`, `--require-intervention`,
`--no-nestloop`, and `--output`. The benchmark does not contact
ClinicalTrials.gov or modify persistent trial data. It requires permission to
create temporary PostgreSQL tables.
