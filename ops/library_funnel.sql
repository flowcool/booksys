-- Canonical read-only library funnel. Run with search_path set to the Booksys schema.
-- One asset can carry origins from several sources; per-source rows count it once per source.
WITH origin_source AS MATERIALIZED (
  SELECT o.id, o.state,
    CASE
      WHEN o.source_ref LIKE 'external:telegram-archive/%' THEN split_part(o.source_ref, '/', 2)
      WHEN o.source_ref LIKE 'external:booksys/telegram/%' THEN
        CASE split_part(split_part(o.source_ref, '/', 3), '_', 1)
          WHEN '1235693416' THEN 'BD_X18'
          WHEN '1219883119' THEN 'bd_fr'
          WHEN '1288796629' THEN 'webtoons-vf'
          ELSE 'telegram:' || split_part(split_part(o.source_ref, '/', 3), '_', 1) END
      WHEN o.source_ref ~ '^https?://' THEN substring(o.source_ref FROM '^https?://([^/]+)')
      ELSE 'external' END AS source,
    CASE
      WHEN o.source_ref LIKE 'external:telegram-archive/%' THEN 'archive'
      WHEN o.source_ref LIKE 'external:booksys/telegram/%' THEN 'pull'
      WHEN o.source_ref ~ '^https?://' THEN 'collection'
      ELSE 'manual' END AS channel
  FROM origins o
),
asset_record AS MATERIALIZED (
  SELECT a.id, a.identity_status, a.work_result_status, d.work_result::jsonb AS work,
         d.details::jsonb AS decision, e.details::jsonb AS evidence,
         coalesce(a.disposition, '') AS disposition, m.outcome AS search_outcome
  FROM assets a LEFT JOIN asset_decision d ON d.asset=a.id
  LEFT JOIN asset_evidence e ON e.asset=a.id
  LEFT JOIN asset_metadata m ON m.asset=a.id
),
asset_fact AS MATERIALIZED (
  SELECT ar.id AS asset,
    coalesce(op.status, 'none') AS admission,
    coalesce(ar.identity_status, 'unknown') AS identity,
    ar.work_result_status AS work_status,
    ar.work ->> 'reason_code' AS reason_code,
    EXISTS (SELECT 1 FROM work_items m WHERE m.stage = 'metadata' AND m.item = ar.id
            AND m.input_rev LIKE 'identification-replay:%') AS identification_replay_scheduled,
    -- Same rule as library/identification_limit.py. A file without a count was searched by an older worker.
    ar.work_result_status IN ('review', 'no_match') AND ar.disposition NOT IN ('exclude', 'defer')
      AND coalesce(CASE WHEN ar.evidence -> 'identification_failures' IS NULL THEN ar.search_outcome = 'done'
                        ELSE ar.evidence #> '{identification_failures,manual}' IS NOT NULL END, false)
      AS manual_treatment,
    coalesce(ar.work ->> 'reason', '(no work result)') AS reason,
    coalesce(ar.work -> 'attempts' -> -1 ->> 'status', '(no attempt)') AS last_attempt,
    coalesce(jsonb_path_exists(ar.evidence, '$.barcode.codes[*].isbn'), false) AS has_isbn,
    coalesce(ar.evidence -> 'printed' ->> 'status', '(not read)') AS printed,
    jsonb_array_length(CASE WHEN jsonb_typeof(ar.decision -> 'bdnex' -> 'candidates') = 'array'
      THEN ar.decision -> 'bdnex' -> 'candidates' ELSE '[]'::jsonb END) AS bdnex_candidates,
    (SELECT CASE e.detail
        WHEN 'unknown Reading CBZ published' THEN 'published'
        WHEN 'unknown Reading copy already published' THEN 'already_published'
        WHEN 'unknown Admission is outside continuous reading scope' THEN 'out_of_scope'
        WHEN 'unknown Admission precedes the continuous reading cutoff' THEN 'out_of_scope'
        ELSE 'unclassified' END
      FROM work_items w
      -- WorkActor stores the serialized completion proof in work_events.detail.
      LEFT JOIN LATERAL (
        SELECT e.at, e.from_state, e.to_state, e.detail
        FROM work_events e WHERE e.stage = w.stage AND e.item = w.item
        ORDER BY e.id DESC LIMIT 1
      ) e ON e.at = w.completed_at AND e.from_state = 'claimed' AND e.to_state = 'done'
      WHERE w.stage = 'reading' AND w.item = ar.id AND w.state = 'done') AS reading_outcome
  FROM asset_record ar LEFT JOIN asset_admission ad ON ad.asset = ar.id
  LEFT JOIN copy_operations op ON (op.namespace,op.id)=('admission',ad.operation)
),
asset_source AS MATERIALIZED (
  SELECT DISTINCT ar.source AS asset, os.source, os.channel
  FROM asset_origin ar JOIN origin_source os ON os.id=ar.target
),
origin_rows AS (
  SELECT source, channel, sum(n) AS origins,
    jsonb_object_agg(state, n ORDER BY state) AS states
  FROM (SELECT source, channel, coalesce(state, '(none)') AS state, count(*) AS n
        FROM origin_source GROUP BY 1, 2, 3) s
  GROUP BY 1, 2
),
asset_rows AS (
  SELECT s.source, s.channel, count(*) AS assets,
    count(*) FILTER (WHERE f.admission = 'classified') AS classified,
    count(*) FILTER (WHERE f.admission = 'holding') AS holding,
    count(*) FILTER (WHERE f.admission = 'periodical') AS periodical,
    count(*) FILTER (WHERE f.admission = 'webtoon') AS webtoon,
    count(*) FILTER (WHERE f.admission = 'none') AS no_admission,
    count(*) FILTER (WHERE f.work_status = 'private' AND f.reason_code = 'chapter') AS private_chapter,
    count(*) FILTER (WHERE f.work_status = 'private' AND f.reason_code = 'extract') AS private_extract,
    count(*) FILTER (WHERE f.work_status = 'identified' AND f.reason_code = 'printed_isbn_match') AS printed_isbn_resolved,
    count(*) FILTER (WHERE f.identification_replay_scheduled) AS identification_replay_scheduled,
    count(*) FILTER (WHERE f.manual_treatment) AS manual_treatment,
    count(*) FILTER (WHERE f.reading_outcome = 'published') AS reading_published,
    count(*) FILTER (WHERE f.reading_outcome = 'already_published') AS reading_already_published,
    count(*) FILTER (WHERE f.reading_outcome = 'out_of_scope') AS reading_out_of_scope,
    count(*) FILTER (WHERE f.reading_outcome = 'unclassified') AS reading_done_unclassified
  FROM asset_source s JOIN asset_fact f USING (asset)
  GROUP BY 1, 2
),
unresolved AS (
  SELECT DISTINCT s.source, f.*
  FROM asset_source s JOIN asset_fact f USING (asset)
  WHERE f.admission IN ('holding', 'none') AND f.work_status IS DISTINCT FROM 'private'
),
unresolved_rows AS (
  SELECT source, count(*) AS assets,
    count(*) FILTER (WHERE bdnex_candidates = 0) AS no_bdnex_candidate,
    count(*) FILTER (WHERE has_isbn) AS isbn,
    count(*) FILTER (WHERE printed = 'ok') AS printed_ok,
    count(*) FILTER (WHERE printed = 'unavailable') AS printed_unavailable,
    count(*) FILTER (WHERE printed NOT IN ('ok', 'unavailable')) AS printed_not_read,
    count(*) FILTER (WHERE NOT has_isbn AND printed <> 'ok') AS no_evidence
  FROM unresolved GROUP BY 1
),
reason_rows AS (
  SELECT source, reason, last_attempt, n FROM (
    SELECT source, reason, last_attempt, count(*) AS n,
      row_number() OVER (PARTITION BY source ORDER BY count(*) DESC, reason, last_attempt) AS rank
    FROM unresolved GROUP BY 1, 2, 3) ranked
  WHERE rank <= 12
),
pivot_rows AS (
  SELECT source, reason_code, reason, work_status, last_attempt,
    CASE bdnex_candidates WHEN 0 THEN 'none' WHEN 1 THEN 'one' ELSE 'multiple' END AS bdnex_candidates,
    printed, has_isbn, admission, count(*) AS n
  FROM unresolved
  GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
),
stage_rows AS (
  SELECT stage, state, count(*) AS items FROM work_items
  WHERE state NOT IN ('done', 'superseded') GROUP BY 1, 2
),
totals AS (
  SELECT count(*) AS assets,
    count(*) FILTER (WHERE admission = 'classified') AS classified,
    count(*) FILTER (WHERE admission = 'holding') AS holding,
    count(*) FILTER (WHERE admission = 'periodical') AS periodical,
    count(*) FILTER (WHERE admission = 'webtoon') AS webtoon,
    count(*) FILTER (WHERE admission = 'none') AS no_admission,
    count(*) FILTER (WHERE work_status = 'private' AND reason_code = 'chapter') AS private_chapter,
    count(*) FILTER (WHERE work_status = 'private' AND reason_code = 'extract') AS private_extract,
    count(*) FILTER (WHERE work_status = 'identified' AND reason_code = 'printed_isbn_match') AS printed_isbn_resolved,
    count(*) FILTER (WHERE identification_replay_scheduled) AS identification_replay_scheduled,
    count(*) FILTER (WHERE manual_treatment) AS manual_treatment,
    count(*) FILTER (WHERE reading_outcome = 'published') AS reading_published,
    count(*) FILTER (WHERE reading_outcome = 'already_published') AS reading_already_published,
    count(*) FILTER (WHERE reading_outcome = 'out_of_scope') AS reading_out_of_scope,
    count(*) FILTER (WHERE reading_outcome = 'unclassified') AS reading_done_unclassified
  FROM asset_fact
)
SELECT jsonb_build_object(
  'schema', 1,
  'measured_at', now(),
  'origins', coalesce((SELECT jsonb_agg(to_jsonb(o) ORDER BY o.origins DESC, o.source, o.channel) FROM origin_rows o), '[]'),
  'assets', coalesce((SELECT jsonb_agg(to_jsonb(a) ORDER BY a.assets DESC, a.source, a.channel) FROM asset_rows a), '[]'),
  'asset_totals', (SELECT to_jsonb(t) FROM totals t),
  'unresolved', coalesce((SELECT jsonb_agg(to_jsonb(u) ORDER BY u.assets DESC, u.source) FROM unresolved_rows u), '[]'),
  'unresolved_reasons', coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY r.source, r.n DESC, r.reason, r.last_attempt) FROM reason_rows r), '[]'),
  'unresolved_pivot', coalesce((SELECT jsonb_agg(to_jsonb(p)
    ORDER BY p.source, p.n DESC, p.reason_code, p.reason, p.work_status, p.last_attempt,
             p.bdnex_candidates, p.printed, p.has_isbn, p.admission) FROM pivot_rows p), '[]'),
  'open_work', coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY s.stage, s.state) FROM stage_rows s), '[]')
)::text;
