# Optional PMC bulk setup

PMC XML can be prepopulated from NCBI's bulk archive listings. This is optional because the current bulk XML paths are exposed under NCBI's `deprecated` FTP tree and may not remain available indefinitely. Normal on-demand article retrieval does not require this setup.

The setup uses the configured cache-data directory (`DOCUMENT_TOOLS_CACHE_DATA_DIR`, or `<CACHE_DIR>/data` by default). No Snakemake installation is required.

Download and extract the filesystem cache:

```bash
poetry run python scripts/pmc_ftp_setup.py all
```

The steps can also be run independently:

```bash
poetry run python scripts/pmc_ftp_setup.py download
poetry run python scripts/pmc_ftp_setup.py extract
```

Existing archives and extracted archives are skipped, so both commands are safe to rerun. Baseline archives are extracted concurrently; incremental archives are applied sequentially in date order.

Historical OCR archives are not part of the default setup. `--historical-ocr` only downloads those archives; the current extractor, PostgreSQL backfill, and runtime PMC lookup do not consume them:

```bash
poetry run python scripts/pmc_ftp_setup.py download --historical-ocr
```

Use that option only when you need the raw OCR archives for separate/manual processing.

The default `all` command only prepopulates the filesystem. It intentionally does **not** load every article into PostgreSQL. Full database backfill is a separate explicit operation. Backfill stores the source XML only; Markdown is generated lazily when a document is requested:

```bash
poetry run python scripts/pmc_ftp_setup.py backfill
```

Use `--batch-size` to control PostgreSQL backfill batches and `--workers` to control parallel baseline extraction:

```bash
poetry run python scripts/pmc_ftp_setup.py extract --workers 16
poetry run python scripts/pmc_ftp_setup.py backfill --batch-size 2000
```

A one-off cache-data location can be supplied without changing the environment:

```bash
poetry run python scripts/pmc_ftp_setup.py all --data-dir /projects/shared/document_tools_data
```
