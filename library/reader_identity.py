"""Stored work evidence for comparing classified reader copies."""
from __future__ import annotations

import time
from typing import Any

from psycopg import sql

from library.postgres import Database, DeadlineConnection
from library.primitives import LibraryError


# Use the same JSON representation as the previous classified_works query.
# Keep the inputs to reader_selection.identity, including its provider fallback.
# Retain the SQL edition_id separately as the previous reader did.
PROJECTION_SQL = """
    WITH source AS MATERIALIZED (
        SELECT (payload::json #> '{record,work_result}')::jsonb AS result
    )
    SELECT CASE WHEN result->'status' = '"identified"'::jsonb THEN
        jsonb_build_object(
            'status', result->'status',
            'work', CASE WHEN jsonb_typeof(result->'work') = 'object' THEN
                jsonb_build_object(
                    'title', result #> '{work,title}',
                    'series', result #> '{work,series}',
                    'number', result #> '{work,number}',
                    'integral', result #> '{work,integral}',
                    'author', result #> '{work,author}',
                    'contributors', result #> '{work,contributors}')
                ELSE result->'work' END,
            'field_conflicts', CASE WHEN jsonb_typeof(result->'field_conflicts') = 'object' THEN
                to_jsonb(ARRAY(
                    SELECT key FROM jsonb_object_keys(result->'field_conflicts') AS key
                    WHERE key IN ('title', 'series', 'number', 'integral', 'author', 'contributors')))
                ELSE COALESCE(result->'field_conflicts', '[]'::jsonb) END,
            'concordant_candidates', CASE WHEN jsonb_typeof(result->'concordant_candidates') = 'array' THEN
                COALESCE((
                    SELECT jsonb_agg(
                        CASE WHEN jsonb_typeof(candidate) <> 'object' THEN candidate
                        WHEN candidate->>'source' = 'bedetheque' THEN
                            jsonb_build_object('source', candidate->'source',
                                'edition_ref', candidate->'edition_ref',
                                'provenance', CASE WHEN candidate->'provenance' IS NULL
                                    OR jsonb_typeof(candidate->'provenance') = 'object' THEN
                                        jsonb_build_object('canonical_album_ref',
                                            candidate #> '{provenance,canonical_album_ref}')
                                    ELSE candidate->'provenance' END)
                        ELSE jsonb_build_object('source', candidate->'source',
                            'work_ref', candidate->'work_ref')
                        END ORDER BY position)
                    FROM jsonb_array_elements(result->'concordant_candidates')
                         WITH ORDINALITY AS c(candidate, position)
                ), '[]'::jsonb)
                ELSE COALESCE(result->'concordant_candidates', '[]'::jsonb) END)
        ELSE '{}'::jsonb END
    FROM source
"""

READY_SQL = """EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='assets'::regclass
    AND attname='reader_identity' AND attnotnull AND NOT attisdropped)"""


def install(db: DeadlineConnection, namespace: str) -> None:
    """Install the additive column and its writer, including for schema 2 workers."""
    db.execute('ALTER TABLE assets ADD COLUMN IF NOT EXISTS reader_identity JSONB')
    if db.execute("SELECT to_regprocedure('reader_identity_v1(text)')").fetchone() == (None,):
        db.execute(f"""CREATE FUNCTION reader_identity_v1(payload text) RETURNS jsonb
            LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
            SECURITY INVOKER SET search_path=pg_catalog AS $body$
            {PROJECTION_SQL}
            $body$""")
        db.execute(sql.SQL("""
            CREATE FUNCTION set_reader_identity_v1() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog AS $body$
            BEGIN
                NEW.reader_identity := {}.reader_identity_v1(NEW.payload);
                RETURN NEW;
            END
            $body$""").format(sql.Identifier(namespace)))
    db.execute("""
        CREATE OR REPLACE TRIGGER set_reader_identity
        BEFORE INSERT OR UPDATE OF payload ON assets
        FOR EACH ROW EXECUTE FUNCTION set_reader_identity_v1()
    """)


def require_complete(db: DeadlineConnection) -> None:
    db.execute('ALTER TABLE assets ALTER COLUMN reader_identity SET NOT NULL')


def _revision(db: DeadlineConnection, authority: str) -> int:
    row = db.execute('SELECT authority_id,schema_version,global_revision FROM meta '
                     'WHERE singleton=1 FOR UPDATE').fetchone()
    if row is None or row[:2] != (authority, 2):
        raise LibraryError('Reader identity conversion requires the exact schema-2 authority')
    return int(row[2])


def backfill(database: Database, *, authority: str, seconds: int, batch_size: int = 200) -> dict[str, Any]:
    """Commit bounded batches. NULL tracks rows still to convert."""
    if seconds <= 0 or batch_size <= 0:
        raise LibraryError('Reader identity conversion requires a positive deadline and batch size')
    start = time.monotonic()
    stop = start + seconds
    with database.connection(write=True, seconds=seconds) as db:
        revision = _revision(db, authority)
        install(db, database.schema)
    updated = 0
    while True:
        with database.connection(write=True, seconds=stop - time.monotonic()) as db:
            if _revision(db, authority) != revision:
                raise LibraryError('Catalogue revision changed during reader identity conversion')
            count = db.execute("""
                WITH batch AS (
                    SELECT id FROM assets WHERE reader_identity IS NULL ORDER BY id LIMIT %s
                )
                UPDATE assets AS a SET reader_identity=reader_identity_v1(a.payload)
                FROM batch WHERE a.id=batch.id
            """, (batch_size,)).rowcount
        updated += count
        if count < batch_size:
            break
    with database.connection(write=True, seconds=stop - time.monotonic()) as db:
        if _revision(db, authority) != revision:
            raise LibraryError('Catalogue revision changed during reader identity conversion')
        db.execute('LOCK TABLE assets IN SHARE ROW EXCLUSIVE MODE')
        row = db.execute("""
            SELECT count(*), min(id) FILTER (
                WHERE reader_identity IS DISTINCT FROM reader_identity_v1(payload))
            FROM assets
        """).fetchone()
        assert row is not None
        checked, mismatch = row
        if mismatch is not None:
            raise LibraryError(f'Reader identity readback mismatch: assets {mismatch}')
        require_complete(db)
    return {'status': 'conversion_committed', 'authority': authority, 'schema': database.schema,
            'schema_version': 2, 'global_revision': revision, 'assets_updated': updated,
            'assets_checked': checked, 'elapsed_seconds': round(time.monotonic() - start, 3)}
