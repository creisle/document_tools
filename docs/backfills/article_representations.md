# Recompute stored article representations

Use `scripts/recompute_article_representations.py` only when stored PMC/PubMed XML needs its derived Markdown or plain-text representation regenerated, for example after changing `biomed_article_converter` behavior. Normal retrieval generates missing representations lazily, so most users do not need this backfill.

The script scans every stored PMC row and PubMed abstract row with non-null XML and overwrites both `md` and `text` from that XML:

```bash
poetry run python scripts/recompute_article_representations.py
```

The default batch size is 500:

```bash
poetry run python scripts/recompute_article_representations.py --batch-size 1000
```

Before processing, the script adds the `md` and `text` columns if they are missing. Each successful batch is committed. Conversion failures are logged and skipped while the remaining records continue. Back up the database first if existing derived representations need to be preserved for comparison.
