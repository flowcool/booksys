"""Evidence for choosing a reader copy of a confirmed work."""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from library.primitives import LibraryError
from library.work_identity import IDENTITY_FIELDS, accepted_work, creator_names, informative, normalized

if TYPE_CHECKING:
    from library.catalog import Catalog
    from library.store import Store

# Continuous reading publishes a copy only when one of its origins satisfies this.
READING_ORIGIN = """src.availability='validated'
    AND (NOT starts_with(src.source_ref, 'external:') OR src.payload::json #> '{record,telegram}' IS NOT NULL)"""


def outside_reading_scope(store: Store, asset: str) -> bool:
    """Continuous reading never publishes this copy."""
    with store._database.connection() as db:
        return db.execute(f'SELECT 1 FROM origins src WHERE src.asset_id=%s AND {READING_ORIGIN} LIMIT 1',
                          (asset,)).fetchone() is None


def identity(asset: dict[str, Any]) -> dict[str, Any]:
    work = accepted_work(asset) or {}
    conflicts = work.get('field_conflicts', {})
    if not work or set(conflicts) & {*IDENTITY_FIELDS, 'author', 'contributors'}:
        return {}
    refs: dict[str, set[str]] = {}
    for row in asset['work_result'].get('concordant_candidates', []):
        provider = row.get('source')
        ref = (row.get('provenance', {}).get('canonical_album_ref') or row.get('edition_ref')
               if provider == 'bedetheque' else row.get('work_ref'))
        if provider and ref:
            refs.setdefault(provider, set()).add(str(ref))
    fields = {field: normalized(work[field], field) for field in IDENTITY_FIELDS
              if work.get(field) not in (None, '')}
    if not informative(work.get('title')):
        fields.pop('title', None)
    return {'fields': fields, 'refs': refs, 'creators': creator_names(work),
            'edition': asset.get('edition') or (asset.get('identity') or {}).get('edition')}


def work_comparison(left: dict[str, Any], right: dict[str, Any]) -> tuple[bool, bool]:
    """Return whether there is a review lead and whether work agreement is strong."""
    if not left or not right:
        return False, False
    a, b = left['fields'], right['fields']
    shared = left['refs'].keys() & right['refs'].keys()
    reference = any(left['refs'][p] & right['refs'][p] for p in shared)
    numbered = a.get('series') and a.get('number') and all(a[k] == b.get(k) for k in ('series', 'number'))
    titled = a.get('title') and a['title'] == b.get('title')
    if not (reference or numbered or titled):
        return False, False
    # Many volumes use the series name as their title. Another number or series
    # with another Bedetheque album then proves another work.
    if (not reference and not numbered and 'bedetheque' in shared
            and any(a.get(k) and b.get(k) and a[k] != b[k] for k in ('series', 'number'))):
        return False, False
    if (any(a[k] != b[k] for k in a.keys() & b.keys())
            or any(not left['refs'][p] & right['refs'][p] for p in shared)):
        return True, False
    primary = [(left['creators'][role], right['creators'][role]) for role in left['creators']]
    if any(x and y and not x & y for x, y in primary):
        return True, False
    return True, bool((reference and (numbered or titled)) or
                      (titled and (numbered or any(x & y for x, y in primary))))


def keeps_edition(incoming: dict[str, Any], default: dict[str, Any]) -> bool:
    return incoming['edition'] is None or incoming['edition'] == default['edition']


def same_scan_work(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return work_comparison(left, right)[1] and (keeps_edition(left, right) or keeps_edition(right, left))


def work_leads(work: dict[str, Any]) -> set[tuple[str, ...]]:
    if not work:
        return set()
    fields = work['fields']
    keys: set[tuple[str, ...]] = {
        ('reference', source, ref) for source, refs in work['refs'].items() for ref in refs}
    if fields.get('series') and fields.get('number'):
        keys.add(('number', fields['series'], fields['number']))
    if fields.get('title'):
        keys.add(('title', fields['title']))
    return keys


def output_pages(asset: str, record: dict[str, Any]) -> tuple[str, ...]:
    """Extract the ordered page digests from verified publication evidence."""
    result = record.get('transformation', {})
    pages = result.get('page_manifest')
    if (result.get('status') != 'validated' or result.get('source_asset_sha256') != asset
            or result.get('artifact_sha256') != record.get('manifest', {}).get('book.cbz')
            or not isinstance(pages, list) or not pages or len(pages) != result.get('pages')):
        return ()
    digests = []
    for page in pages:
        if not isinstance(page, dict) or not re.fullmatch('[0-9a-f]{64}', str(page.get('sha256', ''))):
            return ()
        digests.append(page['sha256'])
    return tuple(digests)


def copies_signature(asset: dict[str, Any]) -> str | None:
    return (asset.get('reader_selection') or asset.get('admission') or {}).get('signature')


def recheck_reviews(catalog: Catalog, assets: list[str], library: Path | None, *, apply_changes: bool) -> dict[str, Any]:
    from datetime import datetime, timezone
    from library.reading import Candidate, configured, select_candidate
    from library.reading_continuous import ReadingContinuous, SCAN_WAIT
    from library.content_screen import blocked
    from library.operational_state import CopyOperations

    store = catalog.backend()
    operations = CopyOperations(store._database, 'admission')
    with store._database.connection() as db:
        held = {row[0] for row in db.execute(
            "SELECT a.id FROM assets a JOIN reader_selections s ON s.digest=a.selection "
            "WHERE coalesce(s.review, s.residual::json->>'review')='work_unconfirmed' "
            "UNION SELECT item FROM work_items WHERE stage='reading' AND state='blocked' AND wait_reason=%s",
            (SCAN_WAIT,))}
    if invalid := set(assets) - held:
        raise LibraryError('Unknown or unheld asset: ' + ', '.join(sorted(invalid)))
    keys = sorted(set(assets) or held)
    if not apply_changes:
        publisher = configured(catalog.directory)
        if not library or not publisher:
            raise LibraryError('Preview requires --library and a configured reading root')
        journal = publisher.journal()
        service = ReadingContinuous(catalog, library, publisher, datetime.now(timezone.utc), backfill=True)

        def label(asset: dict[str, Any]) -> str:
            work = asset.get('work_result', {}).get('work', {})
            return ' - '.join(str(work[k]) for k in ('series', 'number', 'title') if work.get(k) not in (None, ''))

        rows = []
        for key in keys:
            row = {'asset': key, 'title': ''}
            try:
                asset = store.get('assets', key, media=False) or {}
                row['title'] = label(asset)
                book = select_candidate(catalog, library, key, journal.records, allow_scan_review=True,
                                        allow_integrals=True, allow_catalogue_one_shots=True,
                                        locations=journal.locations, legacy_keys=journal.legacy_keys)
                if not isinstance(book, Candidate):
                    raise LibraryError('Reading copy already reserved')
                action, peer = service.check_scan_choice(book, asset['admission']['operation'], journal, preview=True)
                if action in ('replace', 'retain'):
                    prior = journal.records[peer]
                    row['target'] = journal.locations.get(peer, (prior['target'], ''))[0] or prior['target']
                    peer = prior['asset']
                other = store.get('assets', peer, media=False) if peer else None
                row.update(action=action if book.scan_comparable else 'publish, not compared',
                           peer=peer, peer_title=label(other or {}))
                if action == 'publish':
                    row['target'] = publisher.choose_target(book, *journal)
            except (LibraryError, OSError, KeyError, ValueError) as exc:
                row['error'] = str(exc)
            rows.append(row)
        service.close()
        return {'reviews': rows}

    eligible = {key for key, work in store.classified_identities() if work}
    released = []
    for key in keys:
        if key not in eligible:
            continue
        state = catalog.result_set('admit', {'assets': [key]}, media=False)
        asset = state['assets'][key]
        selection, admission = asset.get('reader_selection', {}), asset.get('admission', {})
        if (blocked(state, key) or operations.has_nonterminal(key) or selection.get('review') != 'work_unconfirmed'
                or admission.get('status') != 'classified'
                or selection.get('signature') != admission.get('signature')):
            continue
        selection['review'] = 'pages_differ'
        catalog.save(state, expected=state['revision'])
        released.append(key)
    return {'held': len(held), 'released_assets': released}
