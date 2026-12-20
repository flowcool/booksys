-- Run with psql as the schema owner. Each index build needs its own transaction.
\set ON_ERROR_STOP on

CREATE INDEX CONCURRENTLY IF NOT EXISTS work_active
    ON booksys.work_items(stage,next_at,ready_at,item)
    WHERE state IN ('ready','waiting') OR (state='blocked' AND wait_reason='effect_uncertain');

CREATE INDEX CONCURRENTLY IF NOT EXISTS work_recent_copies
    ON booksys.work_items(completed_at DESC,item) WHERE stage='copies';

CREATE INDEX CONCURRENTLY IF NOT EXISTS origins_external_reopen
    ON booksys.origins(id)
    WHERE availability IN ('pending','rejected') AND parent_origin IS NULL AND source_ref LIKE 'external:%';

CREATE INDEX CONCURRENTLY IF NOT EXISTS assets_revision ON booksys.assets(revision,id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS origins_revision ON booksys.origins(revision,id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS collection_queued_package
    ON booksys.collection_submissions(package_id) WHERE status='queued';

CREATE INDEX CONCURRENTLY IF NOT EXISTS retirement_pending_release
    ON booksys.retirement_acquisitions(source) WHERE phase='deleting' AND release;

CREATE INDEX CONCURRENTLY IF NOT EXISTS copy_operations_pending_classified
    ON booksys.copy_operations(namespace,created_at,id)
    WHERE status='classified' AND phase IN ('transforming','prepared','verified','published');

DO $check$
DECLARE
    missing text;
BEGIN
    SELECT string_agg(index_name, ', ' ORDER BY index_name) INTO missing
    FROM (VALUES
        ('work_active', 'work_items'),
        ('work_recent_copies', 'work_items'),
        ('origins_external_reopen', 'origins'),
        ('assets_revision', 'assets'),
        ('origins_revision', 'origins'),
        ('collection_queued_package', 'collection_submissions'),
        ('retirement_pending_release', 'retirement_acquisitions'),
        ('copy_operations_pending_classified', 'copy_operations')
    ) AS expected(index_name, table_name)
    WHERE NOT EXISTS (
        SELECT FROM pg_index
        WHERE indexrelid = to_regclass('booksys.' || index_name)
          AND indrelid = to_regclass('booksys.' || table_name)
          AND indisvalid AND indisready
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'Missing or invalid worker indexes: %', missing;
    END IF;
END
$check$;
