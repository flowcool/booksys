"""Stored work evidence for comparing classified reader copies."""
from __future__ import annotations

from library.postgres import DeadlineConnection


# Use the same JSON representation as the previous classified_works query.
# Keep the inputs to reader_selection.identity, including its provider fallback.
# Retain the SQL edition_id separately as the previous reader did.
PROJECTION_SQL = """
    WITH source AS MATERIALIZED (
        SELECT decision::jsonb AS result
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

def install(db: DeadlineConnection) -> None:
    db.execute(f"""CREATE FUNCTION reader_identity_v1(decision text) RETURNS jsonb
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
        SECURITY INVOKER SET search_path=pg_catalog AS $body$
        {PROJECTION_SQL}
        $body$""")
