-- Return only the stored inputs needed by the screen, one row at a time.
WITH members AS (
    SELECT p.asset AS id, true AS held, false AS queued FROM asset_admission p
    JOIN copy_operations o ON (o.namespace,o.id)=('admission',p.operation) WHERE o.status='holding'
    UNION ALL
    SELECT id, true, false FROM assets WHERE work_result_status = 'private'
    UNION ALL
    SELECT item, false, true FROM work_items
    WHERE stage IN ('evidence', 'metadata', 'copies', 'reading') AND state IN ('ready', 'claimed', 'waiting', 'blocked')
    UNION ALL
    SELECT unnest(string_to_array(current_setting('booksys.screen_published'), ',')), false, false
), cohort AS MATERIALIZED (
    SELECT id, bool_or(held) AS held, bool_or(queued) AS queued FROM members GROUP BY id
)
SELECT jsonb_build_object(
    'asset', a.id,
    'held', c.held,
    'queued', c.queued,
    'record', jsonb_strip_nulls(jsonb_build_object(
        'disposition', input.record -> 'disposition',
        'disposition_reason', input.record -> 'disposition_reason',
        'adult', input.record -> 'adult',
        'family', input.record -> 'family',
        'genres', input.record -> 'genres',
        'age_rating', input.record -> 'age_rating',
        'recommended_age', input.record -> 'recommended_age',
        'labels', input.record -> 'labels',
        'filename', input.record -> 'filename',
        'embedded', input.record -> 'embedded',
        'overrides', input.record -> 'overrides',
        'assertions', input.record -> 'assertions',
        'captured_hints', input.record -> 'captured_hints',
        'label_hint', input.record -> 'label_hint',
        'printed', jsonb_build_object('pages', input.record #> '{printed,pages}'),
        'file_evidence', jsonb_build_object('readings', input.record #> '{file_evidence,readings}'),
        'work_result', jsonb_build_object(
            'work', input.record #> '{work_result,work}',
            'field_conflicts', input.record #> '{work_result,field_conflicts}',
            'classification', input.record #> '{work_result,classification}',
            'candidates', input.record #> '{work_result,candidates}',
            'concordant_candidates', input.record #> '{work_result,concordant_candidates}'
        ),
        'bdnex', jsonb_build_object(
            'candidates', input.record #> '{bdnex,candidates}',
            'bookys_heading_fallback', jsonb_build_object(
                'candidates', input.record #> '{bdnex,bookys_heading_fallback,candidates}'))
    )),
    'origins', coalesce(related.origins, '{}'::jsonb)
)::text
FROM cohort c
JOIN assets a ON a.id = c.id
LEFT JOIN asset_evidence e ON e.asset=a.id
LEFT JOIN asset_decision d ON d.asset=a.id
LEFT JOIN asset_proof p ON p.asset=a.id
CROSS JOIN LATERAL (
    SELECT coalesce(e.details::jsonb,'{}') || coalesce(d.details::jsonb,'{}')
        || jsonb_build_object('disposition', a.disposition, 'disposition_reason', a.disposition_reason,
                              'work_result', d.work_result::jsonb, 'embedded', p.details::jsonb -> 'embedded') AS record
) input
LEFT JOIN LATERAL (
    SELECT jsonb_object_agg(o.id, jsonb_build_object(
        'source', o.source_ref, 'path', origin_record.record -> 'path',
        'member', origin_record.record -> 'member', 'title', origin_record.record -> 'title',
        'labels', origin_record.record -> 'labels', 'telegram', origin_record.record -> 'telegram'
    )) AS origins
    FROM (
        SELECT r.target FROM asset_origin r WHERE r.source = a.id
        UNION
        SELECT p.target FROM asset_origin r JOIN origin_parent p ON p.source = r.target WHERE r.source = a.id
    ) ids
    JOIN origins o ON o.id = ids.target
    CROSS JOIN LATERAL (SELECT o.payload::jsonb -> 'record' AS record OFFSET 0) origin_record
) related ON true
WHERE a.id >= current_setting('booksys.screen_first')
  AND a.id < current_setting('booksys.screen_last')
ORDER BY a.id;
