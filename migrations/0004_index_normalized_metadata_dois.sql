-- Normalize existing values once so lookups can use plain indexed equality.
BEGIN;
UPDATE article_metadata
SET doi = LOWER(REGEXP_REPLACE(TRIM(doi),
    '^(doi:\s*|https?://(dx\.)?doi\.org/)', '', 'i'))
WHERE doi IS DISTINCT FROM LOWER(REGEXP_REPLACE(TRIM(doi),
    '^(doi:\s*|https?://(dx\.)?doi\.org/)', '', 'i'));
CREATE INDEX IF NOT EXISTS idx_article_metadata_doi ON article_metadata(doi);
ANALYZE article_metadata;
COMMIT;
