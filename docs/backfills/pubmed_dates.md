# Backfill PubMed publication search dates

Use `scripts/backfill_pubdate_search.py` only for metadata rows that were stored before `pubdate_search` was populated consistently, or when publication-date normalization needs to be recomputed. Normal PubMed metadata ingestion populates this field automatically.

The default run fills only rows where `pubdate_search` is null:

```bash
poetry run python scripts/backfill_pubdate_search.py
```

The script processes rows in primary-key order and commits each batch. Use `--batch-size` to change the batch size:

```bash
poetry run python scripts/backfill_pubdate_search.py --batch-size 1000
```

To recompute rows that already have a normalized search date from the stored raw publication dates:

```bash
poetry run python scripts/backfill_pubdate_search.py --recompute
```

To refetch the raw PubMed dates for every selected row and recompute the normalized date:

```bash
poetry run python scripts/backfill_pubdate_search.py --refetch
```

`--refetch` implies revisiting populated rows and bypasses the HTTP cache for the PubMed metadata refresh. If a stored metadata row lacks both PMID and PMCID, the script attempts to recover a unique PMID from its DOI and fails rather than guessing when resolution is ambiguous.

Interrupted runs can resume after the last logged metadata ID:

```bash
poetry run python scripts/backfill_pubdate_search.py --start-id 123456
```

Schema upgrades for older databases are documented separately in [`../../migrations/README.md`](../../migrations/README.md).
