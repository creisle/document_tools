# Diagnose slow `search_trials()` queries

Read-only diagnostic for the supplied **886 melanoma-related condition names** and
`cutoff_date="2026-09-28"`. Uses the existing `document_tools` query helpers and
captures their real SQL, timing, returned row counts, and PostgreSQL query plans.

## Run from the document_manager repository

Extract this bundle into your existing `scripts/` folder:

```bash
tar -xzf trial_search_diagnostic_bundle.tar.gz -C scripts/
poetry run python scripts/diagnose_trial_search.py
```

The default output is `trial_search_diagnosis.json` in the current directory.
Share that file to inspect query plans and identify the bottleneck.

The script does **not** trigger ClinicalTrials.gov updates, even if the normal
`search_trials(sync=True)` call would. It reports the sync watermark and whether
normal search would initiate a sync, to distinguish ingestion from search
performance. It runs read-only SQL and does not create tables or indexes.

## Options

```bash
# Stop after condition matching to separate term lookup from document loading.
poetry run python scripts/diagnose_trial_search.py --skip-document-fetch

# Capture actual per-node timings/buffer accesses for the expensive mapped-name
# lookup. CAUTION: EXPLAIN ANALYZE executes this query an additional time.
poetry run python scripts/diagnose_trial_search.py --analyze-stage normalized_conditions

# Reproduce additional search filters, if applicable.
poetry run python scripts/diagnose_trial_search.py \
  --status RECRUITING --status NOT_YET_RECRUITING --require-intervention

# Increase the per-query timeout (milliseconds), if necessary.
poetry run python scripts/diagnose_trial_search.py --statement-timeout-ms 300000
```

The report includes timings for version selection, Python status/intervention
filtering, raw-name search, normalized-name search, and full document retrieval.
`queries[].execute_seconds` isolates server query/transfer time from Python
`queries[].fetch_seconds` and stage bookkeeping. `queries[].explain.full_plan`
contains PostgreSQL's plan; with `--analyze-stage`, it also includes actual
execution time, rows, and buffer counters.

A 180-second per-statement timeout is used by default so a pathological query
doesn't run indefinitely. If one query fails, the script still writes partial
timings and estimated plans whenever possible.

Requires the currently developed `document_tools` package and a configured
PostgreSQL connection. The diagnostic calls private helpers from the staged
`search_trials()` implementation; it is intended for this repository revision,
not as a public package API.
