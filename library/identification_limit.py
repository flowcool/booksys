"""Stop automatic identification after three completed searches without an accepted identity."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from library.stage_model import instant

LIMIT = 3
FIELD = 'identification_failures'
UNRESOLVED = ('review', 'no_match')
REASON = 'three_failed_searches'
# Older workers kept no count. One completed search is enough for these files.
EARLIER = 'searched_before_limit'
REFUSED = (401, 403)
# Reasons of a cover check that did not compare the two covers.
UNCHECKED_COVER = ('archive_unavailable', 'extraction_unavailable', 'confirmation_unavailable', 'comparison_unavailable')


def manual_reason(asset: dict[str, Any]) -> str:
    """Return why only an operator can continue, or no text.

    The state follows the current result, so an accepted identity ends it.
    """
    if ((asset.get('work_result') or {}).get('status') not in UNRESOLVED
            or asset.get('disposition') in ('exclude', 'defer')):
        return ''
    recorded = asset.get(FIELD)
    if recorded is None:
        return EARLIER if (asset.get('stage_metadata') or {}).get('outcome') == 'done' else ''
    return str(recorded.get('manual', ''))


def _cover_check(asset: dict[str, Any]) -> dict[str, Any]:
    return ((asset.get('work_result') or {}).get('evidence') or {}).get('cover_confirmation') or {}


def interrupted(asset: dict[str, Any], before: dict[str, Any]) -> bool:
    """Whether a local step of this search failed: the cover check, or the reading of the file names.

    The record can also keep the result of an earlier search. That object is unchanged.
    """
    cover, hint = _cover_check(asset), asset.get('label_hint') or {}
    return (cover.get('reason') in UNCHECKED_COVER and cover is not _cover_check(before)
            or bool(hint) and hint is not before.get('label_hint') and hint.get('fields') is None
            and not hint.get('final'))


@dataclass(frozen=True)
class Search:
    """How one automatic search ended. Without a search the outcome is empty."""
    outcome: str = ''
    events: tuple[dict[str, Any], ...] = ()  # Provider events that affect the outcome.
    cooldowns: tuple[dict[str, Any], ...] = ()
    budget_exhausted: bool = False
    technical_fault: bool = False  # The search ended, but one of its steps could not run.


def assess(asset: dict[str, Any], events: list[dict[str, Any]]) -> Search:
    # An invalid BDneX request belongs to this asset and stays in its receipt.
    events = [event for event in events
              if not (event.get('dependency') == 'bdnex'
                      and (event.get('reason') == 'BDneX request invalid'
                           or asset.get('work_result', {}).get('status') == 'identified'))]
    fault = any(event.get('status') == 'interrupted' or event.get('status') == 'unavailable'
                and event.get('http_status') in REFUSED for event in events)
    events = [event for event in events if event.get('status') != 'interrupted']
    cooldowns = [event for event in events if event.get('reason') == 'BDneX cooldown']
    other_events = [event for event in events if event.get('reason') != 'BDneX cooldown']
    temporary = any(event.get('status') == 'unavailable' and (event.get('http_status', 0) == 429
        or event.get('http_status', 0) >= 500 or 'reason' in event and event['reason'] != 'Request budget exhausted')
        for event in other_events)
    budget_exhausted = any(event.get('reason') == 'Request budget exhausted' for event in other_events)
    outcome = ('defer' if budget_exhausted else 'retry' if temporary
               else 'defer' if cooldowns else 'done')
    return Search(outcome, tuple(other_events), tuple(cooldowns), budget_exhausted, fault)


def record_search(asset: dict[str, Any], found: Search, now: datetime) -> None:
    """Count one completed search. A replay and a method change count like any other search."""
    if (asset.get('work_result') or {}).get('status') not in UNRESOLVED:
        return
    count = (asset.get(FIELD) or {}).get('count', 0) + (not found.technical_fault)
    # Write zero too: the field separates a new file from one searched by an older worker.
    asset[FIELD] = {'count': count, 'at': instant(now), **({'manual': REASON} if count >= LIMIT else {})}
