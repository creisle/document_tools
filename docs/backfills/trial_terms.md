# Backfill clinical-trial terms

These procedures are only for databases that already contain trial versions but are missing newer term data or need historical term repair. Normal ingestion stores terms automatically. For the current term model and query examples, see [`../trial_terms.md`](../trial_terms.md).

Schema upgrades are documented separately in [`../../migrations/README.md`](../../migrations/README.md). Apply the required migrations before running the corresponding backfill.

## Backfill all existing historical versions

The history importer drops full JSON for older versions. The historical Hugging Face `conditions` and `interventions` tables contain `(nct_id, nct_version)` and can restore exact-version **reported** terms:

```bash
poetry install --with history
poetry run python scripts/build_trial_history.py \
  --backfill-terms --local-dir /path/to/clinical_trials_history \
  --batch-size 500
```

Omit `--local-dir` to download the three required groups (`core`, `conditions`, `interventions`) from the pinned Hugging Face revision `ea2b04c`. This only replaces `source='reported'` rows; it preserves all existing derived rows.

**MeSH limitation:** the historical `mesh_conditions` and `mesh_interventions` Parquet tables have `nct_id`, `mesh_id`, and `mesh_term` but **no `nct_version`**. They are per-trial annotations, not historical version annotations. Linking them to all versions would misrepresent their temporal provenance, so `--backfill-derived` is unsupported and fails immediately with a clear message. We do not include ancestors.

Recover the full current term extraction only where retained API JSON is available (reported/derived terms plus rule-extracted condition hints):

```bash
poetry run python scripts/build_trial_history.py --backfill-json --batch-size 500
```

Combine with `--backfill-terms` when necessary, placing the JSON pass last. `--backfill-json` replaces all condition/drug sources for the exact JSON version using the current extractor; `--backfill-terms` replaces only reported terms for matching historical versions. New live API loads continue to store derived terms with their MeSH IDs.

### Fill remaining gaps using existing trial versions (no HTTP requests)

After `--backfill-terms` and `--backfill-json`, use the fallback **only** for
otherwise unannotated, non-latest trial versions whose date is strictly later
than the maximum posted date in the pinned Hugging Face snapshot:

```bash
poetry run python scripts/build_trial_history.py --backfill-nearest
```

Each eligible JSON-less target version must have no reported/derived condition rows and no drug rows; existing extracted condition hints do not block fallback. It selects **the closest stored version by date**, regardless of whether the donor has any condition or drug rows. Earlier versions win exact distance ties. The same donor supplies only reported/derived condition and drug terms (with MeSH IDs) where present; extracted hints are not borrowed. A legitimately empty donor results in no copied terms, not a search for a different donor. The provenance table still records that donor with `terms_copied = 0`, preventing repeated attempts. Historical versions covered by the pinned snapshot are never fallback targets. Historical HTTP fetching is **not attempted**.

The `trial_term_fallback` PostgreSQL table records **one row per backfilled
trial version**, containing `nct_id`, `trial_version`, `linked_from_nct_id`,
`linked_from_version`, `direction` (`previous`/`next`), four term-group counts,
`terms_copied`, and `created_at`. The term inserts and provenance are committed
together in a single transaction. Borrowed terms are **approximations**, not
verified terms from that historical version; in particular, a term borrowed
from a later donor might not yet have existed. No CSV is written. When a
full exact-version API record is subsequently reprocessed, its fallback
provenance is removed.

Run the exact-version historical and JSON backfills **before** this fallback. A full one-command run is:

```bash
poetry run python scripts/build_trial_history.py \
  --backfill-terms --backfill-json --backfill-nearest \
  --batch-size 500
```

The default Hugging Face revision remains pinned to `ea2b04c` (the `--revision` argument is optional). When run alone, `--backfill-nearest` may need the pinned `core` Parquet files to determine the actual snapshot cutoff. Pass `--local-dir` pointing at the pinned dataset or `--history-cutoff` set to its verified maximum posted date to avoid a download.

## Rebuild after an incorrect earlier fallback

There is no bundled reset helper. If an older fallback populated incorrect borrowed terms and you need a complete rebuild, back up PostgreSQL and explicitly clear the term/provenance tables:

```sql
BEGIN;
TRUNCATE TABLE trial_term_fallback, trial_condition, trial_drug;
COMMIT;
```

This leaves `trial_document` and stored JSON untouched. Then rerun `--backfill-terms`, `--backfill-json`, and `--backfill-nearest`. Do this only for deliberate maintenance; normal ingestion does not require it.

## Inspect borrowed versions

```sql
SELECT nct_id, trial_version, linked_from_version, direction,
       reported_conditions_copied, derived_conditions_copied,
       reported_drugs_copied, derived_drugs_copied, terms_copied
FROM trial_term_fallback
ORDER BY nct_id, trial_version;
```

To exclude inferred terms from a verified historical analysis:

```sql
SELECT c.*
FROM trial_condition AS c
WHERE NOT EXISTS (
    SELECT 1 FROM trial_term_fallback AS inferred
    WHERE inferred.nct_id = c.nct_id
      AND inferred.trial_version = c.trial_version
);
```

The nearest-version fallback requires the current fallback-provenance schema; see [`../../migrations/README.md`](../../migrations/README.md) if upgrading an existing database.
Existing borrowed term rows are not automatically reconstructed as provenance;
if an older fallback was run without provenance, clear/rebuild the affected term data and rerun the three phases to populate this table accurately.

## Rule-extracted condition hints

For initial candidate retrieval, the importer stores additional conditions as
`source='extracted'` and `mesh_id=NULL`. The original reported and derived
conditions are preserved. These hints are not confirmed patient eligibility.

Eligibility criteria contribute:

- `Solid Tumor`: `solid tumor(s)`, `solid tumour(s)`, `solid cancer(s)`,
  `solid neoplasm(s)`, or `solid malignancy/ies`, including hyphenated forms.
- `Malignant Neoplasm`: phrases such as `malignancy of other histology` or
  `cancer of any histology`. This may indicate an open biomarker-restricted
  cohort without establishing that all solid tumours are eligible.

The trial's official and brief titles are also searched for explicit solid-neoplasm
wording. For example, the title of NCT05848739 includes “Selected Advanced
Unresectable and Metastatic Solid Tumors,” so it yields `Solid Tumor` even when
its registered condition list and eligibility criteria omit that broad term.

When inclusion/exclusion headings can be identified, only inclusion
text is searched. When they cannot be separated, the entire eligibility text
is treated as inclusion to favor recall. These are candidate matches, not
confirmed inclusion or eligibility decisions. `reported` and `derived` retain
their original meanings, and extracted matches remain separately identifiable.

Eligibility-text extraction requires the current trial-condition schema. If this database predates extracted-condition support, apply the relevant schema upgrades first using [`../../migrations/README.md`](../../migrations/README.md).

Newly ingested trial versions receive extracted terms automatically. To add
these to stored versions, run the idempotent, database-only backfill after the schema is current. It reads eligibility and the stored title from `trial_document.text`; it neither
fetches API records nor modifies existing reported/derived terms. It scans the
stored table in bounded primary-key ranges, which may take significant time
on large historical databases:

```bash
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --nct-id NCT04273061 --dry-run
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --nct-id NCT04273061
poetry run python scripts/backfill_extracted_trial_conditions.py
```

If the historical backfill already completed before support for `solid cancer(s)`
was added, run only the newly added rule instead of repeating the general backfill:

```bash
poetry run python scripts/backfill_extracted_trial_conditions.py --solid-cancer-only
```

This mode reads only candidate documents mentioning `solid cancer(s)`, checks
the inclusion criteria, and inserts `Solid Tumor` only when that extracted term
is missing for the trial version. It still scans stored documents in bounded
ID ranges, so it may take time on a large database, but it does not reprocess
the other extraction patterns.

Use `--batch-size 5000` to reduce the number of rows examined per range, or
`--dry-run` for a read-only count. The `--nct-id` option targets one trial for
verification. The backfill inserts only positive matches with `ON CONFLICT DO
NOTHING`; it does not infer negative evidence or remove earlier extracted
records. Trial-version refreshes replace the term set from the original API
eligibility text.

## Biomarker-stripped reported-condition extraction

A conservative additional rule removes recognized biomarker qualifiers from
reported condition names while retaining the underlying disease. Examples:

| Original reported condition | Extracted condition |
| --- | --- |
| `KRAS p.G12C Mutant Advanced Solid Tumors` | `Solid Tumor` |
| `BRAF V600E-mutated melanoma` | `melanoma` |
| `HER2-positive breast cancer` | `breast cancer` |
| `EGFR exon 19 deletion-positive NSCLC` | `NSCLC` |

The rule is independent of cancer type, but only strips recognizable mutation,
variant, expression or fusion syntax when a specific disease remains. It does
not infer a general cancer indication from biomarker-only conditions or generic
phrases such as `locally advanced or metastatic malignancy with KRAS mutation`.
The original registered condition is always retained for later eligibility
checks.

Extraction runs automatically whenever a new trial/version is ingested. To backfill
historical versions that have already been loaded, use the two independent,
idempotent passes below instead of repeating the eligibility scan:

```bash
# Biomarker-stripped hints from registered condition rows (no document reads)
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --reported-conditions-only --nct-id NCT03600883 --dry-run
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --reported-conditions-only

# Solid Tumor hints from stored trial titles (no API calls)
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --titles-only --nct-id NCT05848739 --dry-run
poetry run python scripts/backfill_extracted_trial_conditions.py \
  --titles-only
```

The reported-condition pass reads distinct original names from `trial_condition`
then inserts matching hints for their stored trial versions. The title-only pass
uses the first Markdown heading in each stored trial document. Each pass skips
existing `extracted` rows. Both accept `--dry-run` and `--nct-id` and preserve
historical reported/derived terms. The original eligibility backfill need not
be repeated when enabling these two extractors.
