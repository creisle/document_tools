# Optional backfills

Backfills populate or repair data that normal `document_tools` usage does not require. Most users can ignore this directory.

Backfills are separate from database schema migrations. If an existing PostgreSQL database needs a schema upgrade, see [`migrations/README.md`](../../migrations/README.md) first and apply any required migrations before running a backfill.

Available backfills:

| Backfill | Use when |
| --- | --- |
| [PMC bulk setup](pmc.md) | Prepopulating PMC XML from NCBI bulk archives instead of fetching articles on demand |
| [Article representations](article_representations.md) | Recomputing stored PMC/PubMed Markdown and plain text from existing XML |
| [PubMed publication dates](pubmed_dates.md) | Repairing or recomputing normalized publication search dates for existing metadata |
| [Historical ClinicalTrials.gov records](trial_history.md) | Loading historical trial versions for retrospective cutoff-date queries |
| [Clinical-trial terms](trial_terms.md) | Populating or repairing stored condition/drug terms and extracted condition hints for data that already exists |

These operations can be large or destructive. Read the relevant page before running them and back up PostgreSQL when the procedure modifies existing data.
