"""Temporary claim scope. It has no effect on admission or publication rules."""
from __future__ import annotations

import os

from library.primitives import LibraryError
from library.reading_adult import ADULT_GENRES
from library.telegram_paths import ADULT_SCOPES, ARCHIVE_PREFIX, SCOPES

SCOPED_STAGES = frozenset({'intake', 'evidence', 'metadata', 'copies', 'reading'})


def adult_only_enabled() -> bool:
    value = os.environ.get('BOOKSYS_ADULT_ONLY', '0')
    if value not in ('0', '1'):
        raise LibraryError('BOOKSYS_ADULT_ONLY must be 0 or 1')
    return value == '1'


# Materialize the due IDs and narrow origin links before reading JSON payloads.
# The receipt and identity tests remain equivalent to the ordinary claim scope.
def adult_scope_ctes(stage: str, eligible: str) -> str:
    links = (
        "SELECT item, substring(item FROM 10) AS origin FROM due_items "
        "WHERE starts_with(item, 'external-')"
        if stage == 'intake' else
        "SELECT due.item, link.target FROM due_items due JOIN asset_origin link ON link.source=due.item"
    )
    ctes = f"""
    due_items AS MATERIALIZED (
        SELECT item FROM work_items WHERE stage=%(s)s AND ({eligible})
    ), potential_origins AS MATERIALIZED (
        SELECT DISTINCT link.item, proof.id, scope.archive, scope.channel, scope.topic
        FROM ({links}) link(item, origin)
        LEFT JOIN origin_parent parent ON parent.source=link.origin
        JOIN origins proof ON proof.id=coalesce(parent.target, link.origin)
        JOIN unnest(%(adult_archive)s::text[], %(adult_channel)s::bigint[], %(adult_topic)s::bigint[])
             AS scope(archive, channel, topic)
          ON (proof.source_ref >= 'external:' || scope.archive
              AND proof.source_ref < 'external:' || rtrim(scope.archive, '/') || '0')
          OR (proof.source_ref >= 'external:booksys/telegram/' || scope.channel || '_'
              AND proof.source_ref < 'external:booksys/telegram/' || scope.channel || '`')
    ), telegram_adult AS MATERIALIZED (
        SELECT DISTINCT potential.item
        FROM potential_origins potential
        JOIN origins proof ON proof.id=potential.id
        CROSS JOIN LATERAL (SELECT proof.payload::jsonb->'record' AS record) receipt
        WHERE receipt.record#>'{{telegram,channel}}'=to_jsonb(potential.channel)
          AND receipt.record#>'{{telegram,topic}}'=coalesce(to_jsonb(potential.topic), 'null'::jsonb)
          AND proof.source_ref='external:' || (receipt.record->>'path')
          AND (starts_with(receipt.record->>'path', potential.archive)
               OR (jsonb_typeof(receipt.record#>'{{telegram,message}}')='number'
                   AND receipt.record#>>'{{telegram,message}}' ~ '^[1-9][0-9]*$'
                   AND starts_with(receipt.record->>'path', 'booksys/telegram/' || potential.channel || '_'
                              || (receipt.record#>>'{{telegram,message}}') || '/')))
    )"""
    if stage == 'intake':
        return ctes + ", adult_items AS MATERIALIZED (SELECT item FROM telegram_adult), "
    return ctes + """
    , potential_decisions AS MATERIALIZED (
        SELECT due.item, a.work_result_status, d.work_result::jsonb AS work,
               d.details::jsonb->'overrides' AS overrides
        FROM due_items due JOIN assets a ON a.id=due.item JOIN asset_decision d ON d.asset=a.id
        WHERE a.work_result_status IN ('identified', 'series_identified', 'periodical')
          AND NOT EXISTS (SELECT 1 FROM telegram_adult t WHERE t.item=due.item)
    ), adult_items AS MATERIALIZED (
        SELECT item FROM telegram_adult
        UNION
        SELECT decision.item FROM potential_decisions decision
        WHERE ((CASE WHEN decision.work_result_status='identified' AND decision.overrides ? 'family'
                     THEN decision.overrides->>'family' ELSE decision.work#>>'{work,family}' END)='BD_X18'
               OR (NOT coalesce((decision.work->'field_conflicts') ? 'adult', false)
                   AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(decision.work#>'{classification,provenance}')='array'
                             THEN decision.work#>'{classification,provenance}' ELSE '[]'::jsonb END) claim
                    WHERE claim->>'source'='bedetheque' AND nullif(claim->>'url', '') IS NOT NULL
                      AND ((claim->>'field'='adult' AND claim->'value'='true'::jsonb)
                           OR (claim->>'field'='genres' AND EXISTS (
                            SELECT 1 FROM jsonb_array_elements_text(
                                CASE WHEN jsonb_typeof(claim->'value')='array'
                                     THEN claim->'value' ELSE '[]'::jsonb END) genre
                            WHERE regexp_replace(translate(lower(genre), 'éÉ', 'ee'),
                                                 '^[^a-z]+|[^a-z]+$', '', 'g')=ANY(%(adult_genres)s::text[])
                       )))
               )))
    ), """


def adult_claim_parameters() -> dict[str, list[str] | list[int] | list[int | None]]:
    return {
        'adult_archive': [ARCHIVE_PREFIX + scope + '/' for scope in ADULT_SCOPES],
        'adult_channel': [SCOPES[scope][0] for scope in ADULT_SCOPES],
        'adult_topic': [SCOPES[scope][1] for scope in ADULT_SCOPES],
        'adult_genres': sorted(ADULT_GENRES),
    }
