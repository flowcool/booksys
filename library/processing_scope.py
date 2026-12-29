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


# Use the same persisted path and Telegram receipt as reading_adult.adult_origin.
# An origin or asset ID is selected by its index before inspecting its proof.
TELEGRAM_MATCH = """
    JOIN origins proof ON proof.id=coalesce(parent.target, origin.id)
    CROSS JOIN LATERAL (SELECT proof.payload::jsonb->'record' AS record) receipt
    JOIN unnest(%(adult_archive)s::text[], %(adult_channel)s::bigint[], %(adult_topic)s::bigint[])
         AS scope(archive, channel, topic)
      ON receipt.record#>'{telegram,channel}'=to_jsonb(scope.channel)
     AND receipt.record#>'{telegram,topic}'=coalesce(to_jsonb(scope.topic), 'null'::jsonb)
     AND proof.source_ref='external:' || (receipt.record->>'path')
     AND (starts_with(receipt.record->>'path', scope.archive)
          OR (jsonb_typeof(receipt.record#>'{telegram,message}')='number'
              AND receipt.record#>>'{telegram,message}' ~ '^[1-9][0-9]*$'
              AND starts_with(receipt.record->>'path', 'booksys/telegram/' || scope.channel || '_'
                         || (receipt.record#>>'{telegram,message}') || '/')))
"""
ADULT_INTAKE = f"""
    starts_with(work_items.item, 'external-') AND EXISTS (
        SELECT 1 FROM origins origin
        LEFT JOIN origin_parent parent ON parent.source=origin.id
        {TELEGRAM_MATCH}
        WHERE origin.id=substring(work_items.item FROM 10)
    )
"""
ADULT_ASSET = f"""
    EXISTS (
        SELECT 1 FROM asset_origin link
        JOIN origins origin ON origin.id=link.target
        LEFT JOIN origin_parent parent ON parent.source=origin.id
        {TELEGRAM_MATCH}
        WHERE link.source=work_items.item
    ) OR EXISTS (
        SELECT 1 FROM assets a JOIN asset_decision d ON d.asset=a.id
        CROSS JOIN LATERAL (
            SELECT d.work_result::jsonb AS work, d.details::jsonb->'overrides' AS overrides
        ) decision
        WHERE a.id=work_items.item AND a.work_result_status IN ('identified', 'series_identified', 'periodical')
          AND ((CASE WHEN a.work_result_status='identified' AND decision.overrides ? 'family'
                     THEN decision.overrides->>'family' ELSE decision.work#>>'{{work,family}}' END)='BD_X18'
               OR (NOT coalesce((decision.work->'field_conflicts') ? 'adult', false)
                   AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(decision.work#>'{{classification,provenance}}')='array'
                             THEN decision.work#>'{{classification,provenance}}' ELSE '[]'::jsonb END) claim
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
    )
"""


def adult_claim_parameters() -> dict[str, list[str] | list[int] | list[int | None]]:
    return {
        'adult_archive': [ARCHIVE_PREFIX + scope + '/' for scope in ADULT_SCOPES],
        'adult_channel': [SCOPES[scope][0] for scope in ADULT_SCOPES],
        'adult_topic': [SCOPES[scope][1] for scope in ADULT_SCOPES],
        'adult_genres': sorted(ADULT_GENRES),
    }
