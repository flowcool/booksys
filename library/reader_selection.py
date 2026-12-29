"""Evidence for choosing a reader copy of a confirmed work."""
from __future__ import annotations

import re
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any
from zipfile import ZipFile

from library.primitives import LibraryError
from library.reader_inputs import FileIdentity, fingerprint, verify_source_identity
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


def scan_resolution(path: Path, checksum: str, retained: FileIdentity | None, names: list[str]) -> float:
    """Return the median pixel area of the verified CBZ pages."""
    from PIL import Image

    before = verify_source_identity(path, checksum, retained)
    pixels = []
    with ZipFile(path) as archive:
        for name in names:
            with archive.open(name) as page, Image.open(page) as image:
                pixels.append(image.width * image.height)
    if fingerprint(path) != before:
        raise LibraryError('Scan changed during comparison')
    return median(pixels)


def copies_signature(asset: dict[str, Any]) -> str | None:
    return (asset.get('reader_selection') or asset.get('admission') or {}).get('signature')


def recheck_scan_pair(catalog: Catalog, pair: list[str], *, apply_changes: bool) -> dict[str, list[str]]:
    """Return one confirmed pair to the existing scan choice without opening its copies."""
    from library.content_screen import blocked
    from library.operational_state import CopyOperations

    if len(set(pair)) != 2 or len(pair) != 2 or any(not re.fullmatch('[0-9a-f]{64}', key) for key in pair):
        raise LibraryError('Scan recheck requires two distinct asset IDs')
    store = catalog.backend()
    state = catalog.result_set('admit', {'assets': pair}, media=False)
    if not all(key in state['assets'] for key in pair):
        raise LibraryError('Scan recheck could not read both assets')
    first, second = (identity(state['assets'][key]) for key in pair)
    if not same_scan_work(first, second):
        raise LibraryError('Scan pair does not prove the same work and edition')

    classified = set()
    for key, summary in store.classified_works():
        if key in pair:
            classified.add(key)
            continue
        peer = identity(summary)
        if work_comparison(first, peer)[0] or work_comparison(second, peer)[0]:
            raise LibraryError('Scan pair still has another work lead')
    if classified != set(pair):
        raise LibraryError('Scan recheck requires two eligible classified copies')

    operations = CopyOperations(store._database, 'admission')
    pages = []
    revisable = []
    for key in pair:
        asset = state['assets'][key]
        selection = asset.get('reader_selection') or {}
        admission = asset.get('admission') or {}
        if blocked(state, key) or operations.has_nonterminal(key):
            raise LibraryError('Scan pair includes an excluded copy or an unsettled admission')
        review = selection.get('review')
        if selection and (set(selection) - {'review', 'signature'}
                          or review not in ('work_unconfirmed', 'pages_differ')
                          or selection.get('signature') != admission.get('signature')):
            raise LibraryError('Scan pair has a different review or an unsettled admission')
        pages.append(output_pages(key, admission))
        if review == 'work_unconfirmed':
            revisable.append(key)
    if not pages[0] or len(pages[0]) != len(pages[1]) or pages[0] == pages[1]:
        raise LibraryError('Scan pair requires distinct verified scans with the same page count')

    if catalog.revision != state['revision']:
        raise LibraryError('Catalogue changed during scan pair recheck')
    if apply_changes and revisable:
        for key in revisable:
            state['assets'][key]['reader_selection']['review'] = 'pages_differ'
        change = catalog.prepare(state).change
        # A new competing work can appear outside the pair. Guard the whole revision.
        store.commit(change, expected_revision=state['revision'])
    return {'scan_choice_assets': revisable}


def recheck_reviews(catalog: Catalog, *, apply_changes: bool) -> dict[str, Any]:
    """Release the unconfirmed-work holds that the current comparison no longer supports."""
    from library.content_screen import blocked
    from library.operational_state import CopyOperations

    store = catalog.backend()
    operations = CopyOperations(store._database, 'admission')
    works = [(key, identity(summary)) for key, summary in store.classified_works()]
    with store._database.connection() as db:
        held = {row[0] for row in db.execute(
            "SELECT a.id FROM assets a JOIN reader_selections s ON s.digest=a.selection "
            "WHERE coalesce(s.review, s.residual::json->>'review')='work_unconfirmed'")}
    cleared = [key for key, work in works if key in held and work
               and not any(peer != key and work_comparison(work, other)[0] for peer, other in works)]
    if not apply_changes:
        return {'held': len(held), 'releasable_assets': cleared}
    released = []
    for key in cleared:
        state = catalog.result_set('admit', {'assets': [key]}, media=False)
        asset = state['assets'][key]
        selection, admission = asset.get('reader_selection', {}), asset.get('admission', {})
        if (blocked(state, key) or operations.has_nonterminal(key) or selection.get('review') != 'work_unconfirmed'
                or admission.get('status') != 'classified'
                or selection.get('signature') != admission.get('signature')):
            continue
        asset.pop('reader_selection')
        catalog.save(state, expected=state['revision'])
        released.append(key)
    return {'held': len(held), 'released_assets': released}
