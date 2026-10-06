# Recorded API fixtures

These files are real external-service responses checked into the test suite so tests remain deterministic and do not require network access.

- `pubmed_efetch_abstracts.xml` — NCBI E-utilities PubMed `efetch` XML response containing PMIDs `42561022`, `32897884`, and `31971751`.
- `clinicaltrials_NCT05919264.json` — ClinicalTrials.gov API v2 response for `NCT05919264` (`/api/v2/studies/NCT05919264`).
- `pmc_PMC8279135.xml` — real PMC/JATS full-text XML for `PMC8279135`, used to test prepopulated local PMC cache discovery.

The fixtures should only be refreshed intentionally. Normal `pytest` runs must not contact the external APIs.

Additional captured responses added for offline coverage:

- `pubmed_esearch_leiomyosarcoma_genomics.json`: PubMed ESearch response for `leiomyosarcoma genomics`, first 5 results.
- `pubmed_esummary_42561022_32897884_31971751.json`: PubMed ESummary response for three PMIDs.
- `gene_esummary_7157_672.json`: NCBI Gene ESummary response for TP53 (7157) and BRCA1 (672).
- `clinicaltrials_NCT05267626.json`: ClinicalTrials.gov study response used as an independent parser/rendering fixture.
- `clinicaltrials_*_page1.json`: first-page search responses retained for future pagination tests once matching second-page responses are captured.

The failed zero-byte `/api/int/...history=true` download is intentionally not retained. Public history HTML fixtures are used instead.
