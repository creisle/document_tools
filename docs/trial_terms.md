# Clinical-trial conditions and drugs

`trial_condition` and `trial_drug` retain original term names for each `(nct_id, trial_version)` stored in `trial_document`. Both tables have `name`, `source`, and nullable `mesh_id` columns. Conditions allow `reported`, `derived`, and `extracted`; drugs allow only `reported` and `derived`. Terms cascade-delete when a trial version is removed and are replaced when that same trial version is reloaded, without affecting its other versions.

| Term | Reported source | Derived source |
| --- | --- | --- |
| Conditions | `protocolSection.conditionsModule.conditions` | `derivedSection.conditionBrowseModule.meshes` |
| Drugs | `protocolSection.armsInterventionsModule.interventions` with `type == 'DRUG'` | `derivedSection.interventionBrowseModule.meshes` |

Derived terms are direct MeSH matches, **not ancestors or inferred diagnoses**. Reported intervention types other than `DRUG` are excluded. Derived intervention MeSH terms do not provide an intervention-type association; they are stored as furnished by ClinicalTrials.gov. Keep the `source` column when interpreting results.

Writable connections create the current tables automatically for new databases. Existing databases that need schema upgrades should follow [`../migrations/README.md`](../migrations/README.md).

## Extract terms

All unique disease terms, across all versions:

```sql
SELECT name, source, mesh_id, COUNT(DISTINCT nct_id) AS trials,
       COUNT(*) AS trial_versions
FROM trial_condition
GROUP BY name, source, mesh_id
ORDER BY source, name;
```

All unique drug terms:

```sql
SELECT name, source, mesh_id, COUNT(DISTINCT nct_id) AS trials,
       COUNT(*) AS trial_versions
FROM trial_drug
GROUP BY name, source, mesh_id
ORDER BY source, name;
```

Retrieve terms for the latest version of every trial:

```sql
WITH latest AS (
    SELECT DISTINCT ON (nct_id) nct_id, trial_version
    FROM trial_document
    ORDER BY nct_id, trial_version DESC
)
SELECT c.*
FROM trial_condition AS c
JOIN latest AS l USING (nct_id, trial_version)
ORDER BY c.nct_id, c.source, c.name;
```

For drug terms substitute `trial_drug` for `trial_condition`. For an as-of date, add `WHERE trial_version <= DATE '2025-12-31'` inside the `latest` CTE.

## Rule-extracted condition hints

For initial candidate retrieval, ingestion stores additional conditions as `source='extracted'` and `mesh_id=NULL`. The original reported and derived conditions are preserved. These hints are not confirmed patient eligibility.

Eligibility criteria contribute:

- `Solid Tumor`: `solid tumor(s)`, `solid tumour(s)`, `solid cancer(s)`, `solid neoplasm(s)`, or `solid malignancy/ies`, including hyphenated forms.
- `Malignant Neoplasm`: phrases such as `malignancy of other histology` or `cancer of any histology`. This may indicate an open biomarker-restricted cohort without establishing that all solid tumours are eligible.

The trial's official and brief titles are also searched for explicit solid-neoplasm wording. When inclusion/exclusion headings can be identified, only inclusion text is searched. When they cannot be separated, the entire eligibility text is treated as inclusion to favor recall. These are candidate matches, not confirmed inclusion or eligibility decisions.

## Biomarker-stripped reported conditions

A conservative additional rule removes recognized biomarker qualifiers from reported condition names while retaining the underlying disease. Examples:

| Original reported condition | Extracted condition |
| --- | --- |
| `KRAS p.G12C Mutant Advanced Solid Tumors` | `Solid Tumor` |
| `BRAF V600E-mutated melanoma` | `melanoma` |
| `HER2-positive breast cancer` | `breast cancer` |
| `EGFR exon 19 deletion-positive NSCLC` | `NSCLC` |

The rule only strips recognizable mutation, variant, expression, or fusion syntax when a specific disease remains. It does not infer a general cancer indication from biomarker-only conditions or generic phrases such as `locally advanced or metastatic malignancy with KRAS mutation`. The original registered condition is always retained for later eligibility checks.

Extraction runs automatically whenever a new trial/version is ingested.

## Existing data

If existing stored trial versions predate term storage or one of the extraction rules, do not rerun normal ingestion just to repair them. See [clinical-trial term backfills](backfills/trial_terms.md). Historical ClinicalTrials.gov imports are documented separately under [backfills](backfills/README.md).
