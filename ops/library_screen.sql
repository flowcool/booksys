-- Return only the stored inputs needed by the screen, one row at a time.
WITH cohort AS (
    SELECT asset AS id FROM asset_admission WHERE status = 'holding'
    UNION
    SELECT id FROM assets WHERE work_result_status = 'private'
    UNION
    SELECT item FROM work_items
    WHERE stage IN ('evidence', 'metadata', 'copies', 'reading') AND state IN ('ready', 'claimed', 'waiting', 'blocked')
    UNION
    SELECT unnest(string_to_array(current_setting('booksys.screen_published'), ','))
), input AS NOT MATERIALIZED (
    SELECT a.id, a.payload::jsonb -> 'record' AS record
    FROM cohort JOIN assets a USING (id)
)
SELECT jsonb_build_object(
    'asset', a.id,
    'held', coalesce(p.status = 'holding' OR a.record #>> '{work_result,status}' = 'private', false),
    'queued', EXISTS (SELECT 1 FROM work_items w
        WHERE w.item = a.id AND w.stage IN ('evidence', 'metadata', 'copies', 'reading')
          AND w.state IN ('ready', 'claimed', 'waiting', 'blocked')),
    'record', jsonb_strip_nulls(jsonb_build_object(
        'disposition', a.record -> 'disposition',
        'disposition_reason', a.record -> 'disposition_reason',
        'adult', a.record -> 'adult',
        'family', a.record -> 'family',
        'genres', a.record -> 'genres',
        'age_rating', a.record -> 'age_rating',
        'recommended_age', a.record -> 'recommended_age',
        'labels', a.record -> 'labels',
        'filename', a.record -> 'filename',
        'embedded', a.record -> 'embedded',
        'overrides', a.record -> 'overrides',
        'assertions', a.record -> 'assertions',
        'captured_hints', a.record -> 'captured_hints',
        'label_hint', a.record -> 'label_hint',
        'printed', jsonb_build_object('pages', a.record #> '{printed,pages}'),
        'file_evidence', jsonb_build_object('readings', a.record #> '{file_evidence,readings}'),
        'work_result', jsonb_build_object(
            'work', a.record #> '{work_result,work}',
            'field_conflicts', a.record #> '{work_result,field_conflicts}',
            'classification', a.record #> '{work_result,classification}',
            'candidates', a.record #> '{work_result,candidates}',
            'concordant_candidates', a.record #> '{work_result,concordant_candidates}'
        ),
        'bdnex', jsonb_build_object(
            'candidates', a.record #> '{bdnex,candidates}',
            'bookys_heading_fallback', jsonb_build_object(
                'candidates', a.record #> '{bdnex,bookys_heading_fallback,candidates}'))
    )),
    'origins', coalesce(related.origins, '{}'::jsonb)
)::text
FROM input a
LEFT JOIN asset_admission p ON p.asset = a.id
LEFT JOIN LATERAL (
    SELECT jsonb_object_agg(o.id, jsonb_build_object(
        'source', o.source_ref, 'path', payload.record -> 'path',
        'member', payload.record -> 'member', 'title', payload.record -> 'title',
        'labels', payload.record -> 'labels', 'telegram', payload.record -> 'telegram'
    )) AS origins
    FROM (
        SELECT r.target FROM asset_origin r WHERE r.source = a.id
        UNION
        SELECT p.target FROM asset_origin r JOIN origin_parent p ON p.source = r.target WHERE r.source = a.id
    ) ids
    JOIN origins o ON o.id = ids.target
    CROSS JOIN LATERAL (SELECT o.payload::jsonb -> 'record' AS record) payload
) related ON true
ORDER BY a.id;
