"""Stop automatic identification after three completed searches without an accepted identity."""
from __future__ import annotations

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


def technical_fault(asset: dict[str, Any], events: list[dict[str, Any]]) -> bool:
    """A refused provider or an unreadable page leaves the search incomplete."""
    evidence = (asset.get('work_result') or {}).get('evidence') or {}
    return ((evidence.get('cover_confirmation') or {}).get('reason') == 'extraction_unavailable'
            or any(event.get('status') == 'unavailable' and event.get('http_status') in REFUSED
                   for event in events))


def record_search(asset: dict[str, Any], events: list[dict[str, Any]], now: datetime) -> None:
    """Count one completed search. A replay and a method change count like any other search."""
    if (asset.get('work_result') or {}).get('status') not in UNRESOLVED:
        return
    count = (asset.get(FIELD) or {}).get('count', 0) + (not technical_fault(asset, events))
    # Write zero too: the field separates a new file from one searched by an older worker.
    asset[FIELD] = {'count': count, 'at': instant(now), **({'manual': REASON} if count >= LIMIT else {})}
