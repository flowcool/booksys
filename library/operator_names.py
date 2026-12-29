"""Operator decisions for BD_X18: approved names and confirmed duplicates."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import hashlib
import io
from pathlib import Path
import re
from typing import Any
import unicodedata

from booksys_core.errors import ResultInputsChanged
from library import content_screen
from library.catalog import Catalog
from library.primitives import LibraryError
from library.reading_adult import adult_origin
from library.reading_names import ReadingName, path_key
from library.work_identity import normalized
from library.work_items import WorkHeld

REASON = 'operator_name'
METHOD = 'operator-name-v1'
SCOPE = 'BD_X18'
DUPLICATE_REASON = 'operator_duplicate'
COLUMNS = frozenset(('decision', 'nom_final', 'auteur', 'serie', 'tome', 'chapitre', 'titre', 'asset'))
IDENTIFIED = ('identified', 'series_identified', 'periodical', 'webtoon')
MAX_LIST_BYTES = 8 * 1024**2
MAX_LABEL = 200
HASH = re.compile('[0-9a-f]{64}')


def approved(asset: dict[str, Any]) -> bool:
    """An approval is final: automatic identification must not replace it."""
    return bool((asset.get('work_result') or {}).get('reason_code') == REASON)


def duplicate(asset: dict[str, Any]) -> bool:
    """An operator-confirmed duplicate gets no further work. The row and files stay."""
    return asset.get('disposition') == 'exclude' and asset.get('disposition_reason') == DUPLICATE_REASON


def name_of(proof: dict[str, Any]) -> ReadingName:
    if proof['kind'] == 'one-shot':
        name = ReadingName(SCOPE, proof['series'], proof['title'], kind='one-shot', adult=True)
    else:
        name = ReadingName(SCOPE, proof['series'], proof['title'], volume=proof['volume'],
                           chapter=proof['chapter'], adult=True)
    name.target()
    return name


def work_fields(proof: dict[str, Any]) -> dict[str, str]:
    """Derive the catalogue work from the approval.

    A chapter number carries a `c` mark, so it never equals a volume number.
    """
    number = proof['volume']
    if proof['chapter']:
        number += 'c' + proof['chapter']
    title = proof['title']
    if proof['series'] and normalized(title, 'title') == normalized(proof['series'], 'series'):
        title = ''
    fields = {'family': SCOPE, 'series': proof['series'], 'number': number, 'title': title}
    return {key: value for key, value in fields.items() if value}


def _kind(volume: str, chapter: str) -> str:
    return 'chapter' if chapter else 'volume' if volume else 'one-shot'


def reading_name(result: dict[str, Any], fields: dict[str, Any],
                 origins: dict[str, dict[str, Any]]) -> ReadingName:
    """Build the reading name from the retained approval, or hold the asset."""
    held = WorkHeld('Operator-approved name is invalid or contradicts the work', reason='identity_unknown')
    proof = result.get('operator_name')
    if (result.get('status') != 'identified' or result.get('identification_method') != METHOD
            or not isinstance(proof, dict) or proof.get('method') != METHOD
            or not all(isinstance(proof.get(key), str) for key in ('series', 'title', 'volume', 'chapter'))
            or proof.get('kind') != _kind(proof['volume'], proof['chapter'])):
        raise held
    approval = proof.get('approval')
    if (not isinstance(approval, dict) or not HASH.fullmatch(str(approval.get('list_sha256', '')))
            or not str(approval.get('label') or '').strip()):
        raise held
    expected = work_fields(proof)
    if fields.get('integral') or any((fields.get(key) or '') != expected.get(key, '')
                                     for key in ('family', 'series', 'number', 'title')):
        raise held
    if not in_scope(origins):
        raise held
    try:
        return name_of(proof)
    except LibraryError as exc:
        raise held from exc


def in_scope(origins: dict[str, dict[str, Any]]) -> bool:
    return adult_origin(origins, scopes=(SCOPE,))


def read_list(path: Path) -> tuple[str, int, list[dict[str, Any]]]:
    """Validate the whole list before any write. Return its digest, size and selected rows."""
    from library.reading import target_path

    with path.open('rb') as stream:
        raw = stream.read(MAX_LIST_BYTES + 1)
    if len(raw) > MAX_LIST_BYTES:
        raise LibraryError('Approval list is too large')
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''), delimiter=';', strict=True)
    try:
        if not COLUMNS <= set(reader.fieldnames or ()):
            raise LibraryError('Approval list columns are missing')
        rows = [{key: (value or '').strip() for key, value in row.items() if isinstance(key, str)}
                for row in reader]
    except csv.Error as exc:
        raise LibraryError('Invalid approval list CSV') from exc
    assets: set[str] = set()
    targets: set[str] = set()
    selected = []
    for line, row in enumerate(rows, 2):
        asset = row['asset']
        if asset and asset in assets:
            raise LibraryError(f'Approval list line {line} repeats an asset')
        assets.add(asset)
        if row['decision'] == 'DOUBLON':
            kept = row.get('double_de', '')
            if kept and not HASH.fullmatch(kept):
                try:
                    target_path(kept)
                except LibraryError as exc:
                    raise LibraryError(f'Approval list line {line}: {exc}') from exc
            if kept and kept == asset:
                raise LibraryError(f'Approval list line {line} keeps the duplicate itself')
            selected.append({'asset': asset, 'kept': kept})
        if row['decision'] != 'OUI':
            continue
        try:
            volume, chapter = row['tome'], row['chapitre']
            proof = {'method': METHOD, 'kind': _kind(volume, chapter), 'series': row['serie'],
                     'title': row['titre'], 'volume': volume, 'chapter': chapter}
            name_of(proof)  # Refuse a number that is not a reading number before normalization.
            for field in ('volume', 'chapter'):
                if proof[field]:
                    proof[field] = str(normalized(proof[field], 'number'))
            target = name_of(proof).target()
        except LibraryError as exc:
            raise LibraryError(f'Approval list line {line}: {exc}') from exc
        if unicodedata.normalize('NFC', row['nom_final']) != target:
            raise LibraryError(f'Approval list line {line}: nom_final differs from its fields')
        if path_key(target) in targets:
            raise LibraryError(f'Approval list line {line} repeats a final path')
        targets.add(path_key(target))
        selected.append({'asset': asset, 'author': row['auteur'], 'proof': proof})
    return hashlib.sha256(raw).hexdigest(), len(rows), selected


def _claimed(catalog: Catalog, asset: str) -> bool:
    from library.operational_state import CopyOperations

    database = catalog.backend()._database
    if CopyOperations(database, 'admission').has_nonterminal(asset):
        return True
    with database.connection() as db:
        return db.execute("SELECT 1 FROM work_items WHERE item=%s AND state='claimed'",
                          (asset,)).fetchone() is not None


@dataclass(frozen=True)
class Publications:
    """One read of the reading journal."""
    configured: bool = False
    reserved: frozenset[str] = frozenset()  # Every receipt, pending or not.
    confirmed: frozenset[str] = frozenset()  # Confirmed receipts with their file present.
    targets: dict[str, str] = field(default_factory=dict)  # Reading path key to confirmed asset.


def _publications(catalog: Catalog) -> Publications:
    from library.reading import configured

    publisher = configured(catalog.directory)
    if publisher is None:
        return Publications()
    publisher.guard()
    records = publisher.records()
    locations = publisher.locations(records)
    confirmed: set[str] = set()
    targets: dict[str, str] = {}
    for key, record in records.items():
        current = locations.get(key, (record['target'], ''))[0]
        if not record['pending'] and (publisher.root / current).is_file():
            confirmed.add(record['asset'])
            for target in (record['target'], current):
                targets[path_key(target)] = record['asset']
    return Publications(True, frozenset(record['asset'] for record in records.values()),
                        frozenset(confirmed), targets)


def _kept_asset(catalog: Catalog, row: dict[str, Any], publications: Publications) -> str | None:
    """Resolve the copy to keep. Empty text means that no copy is named."""
    kept = str(row['kept'])
    if HASH.fullmatch(kept):
        return kept
    if kept:
        return publications.targets.get(path_key(kept))
    asset = catalog.backend().get('assets', row['asset'], media=False) if HASH.fullmatch(row['asset']) else None
    return str(((asset or {}).get('reader_selection') or {}).get('duplicate_of') or '')


def _exclude(catalog: Catalog, row: dict[str, Any], approval: dict[str, str], publications: Publications,
             kept: str | None, keepers: set[str], *, apply_changes: bool) -> str:
    key = row['asset']
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        return 'unknown_asset'
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if content_screen.blocked(state, key):
        return 'content_screen'
    if duplicate(asset):
        return 'already_excluded'
    if asset.get('disposition') in ('exclude', 'defer'):
        return 'not_eligible'
    if not in_scope(content_screen.linked_origins(state, key)):
        return 'not_bd_x18'
    if key in publications.reserved:
        return 'already_published'
    if key in keepers:
        return 'kept_by_another_row'
    if kept == '':
        return 'kept_copy_missing'
    if kept is None or kept == key or kept not in publications.confirmed:
        return 'kept_copy_not_published'
    if _claimed(catalog, key):
        return 'in_progress'
    proof = {'kept_asset': kept, 'kept_target': next(
        (target for target, owner in publications.targets.items() if owner == kept), ''), 'approval': approval}
    proof['previous'] = {name: asset[name] for name in ('disposition', 'disposition_reason') if name in asset}
    asset.update(disposition='exclude', disposition_reason=DUPLICATE_REASON, operator_duplicate=proof)
    return _save(catalog, state, 'excluded', apply_changes=apply_changes)


def _save(catalog: Catalog, state: dict[str, Any], outcome: str, *, apply_changes: bool) -> str:
    if apply_changes:
        try:
            catalog.save(state, expected=state['revision'])
        except ResultInputsChanged:
            return 'inputs_changed'
    return outcome


def restore_duplicate(catalog: Catalog, key: str, *, apply_changes: bool) -> dict[str, Any]:
    """Reverse one duplicate exclusion. Never touch another exclusion."""
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        raise LibraryError('Unknown asset')
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if not duplicate(asset):
        raise LibraryError('Asset is not an operator duplicate')
    previous = (asset.pop('operator_duplicate', None) or {}).get('previous', {})
    del asset['disposition'], asset['disposition_reason']
    asset.update(previous)
    outcome = _save(catalog, state, 'restored', apply_changes=apply_changes)
    return {'applied': apply_changes, 'asset': key, 'outcome': outcome}


def _approve(catalog: Catalog, row: dict[str, Any], approval: dict[str, str],
             published: frozenset[str], *, apply_changes: bool) -> str:
    key = row['asset']
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        return 'unknown_asset'
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if content_screen.blocked(state, key):
        return 'content_screen'
    if approved(asset):
        return 'already_approved'
    if (asset.get('work_result') or {}).get('status') in IDENTIFIED:
        return 'already_identified'
    if key in published or (asset.get('admission') or {}).get('status', 'holding') != 'holding':
        return 'already_published'
    from library.admission import eligible_asset
    from library.webtoons import webtoon_origins

    origins = content_screen.linked_origins(state, key)
    valid = {oid: origin for oid, origin in origins.items()
             if origin.get('availability') == 'validated' and origin.get('sha256') == key}
    if not eligible_asset(asset) or not valid:
        return 'not_eligible'
    if not in_scope(valid) or webtoon_origins(state, key):
        return 'not_bd_x18'
    if _claimed(catalog, key):
        return 'in_progress'
    proof = {**row['proof'], 'approval': approval}
    work = work_fields(proof)
    if row['author']:
        work['author'] = row['author']
    asset['work_result'] = {'status': 'identified', 'reason': 'Operator approved the file name',
                            'reason_code': REASON, 'identification_method': METHOD, 'work': work,
                            'field_conflicts': {}, 'candidates': [], 'concordant_candidates': [],
                            'operator_name': proof}
    if content_screen.blocked(state, key):
        return 'content_screen'
    return _save(catalog, state, 'approved', apply_changes=apply_changes)


def approve_names(catalog: Catalog, path: Path, label: str, *, limit: int | None = None,
                  apply_changes: bool) -> dict[str, Any]:
    """Record approved names and duplicates. Discovery then schedules the ordinary work."""
    label = label.strip()
    if not label or len(label) > MAX_LABEL:
        raise LibraryError('Approval requires a short label')
    if limit is not None and limit < 1:
        raise LibraryError('Approval limit must be positive')
    checksum, total, rows = read_list(path)
    approval = {'list_sha256': checksum, 'label': label}
    publications = _publications(catalog)
    duplicates = [row for row in rows if 'kept' in row]
    if duplicates and not publications.configured:
        raise LibraryError('DOUBLON rows require the reading root and its journal')
    kept = {row['asset']: _kept_asset(catalog, row, publications) for row in duplicates}
    keepers = {value for value in kept.values() if value}
    outcomes: dict[str, list[str]] = {}
    for row in rows:
        if limit is not None and len(outcomes.get('approved', ())) + len(outcomes.get('excluded', ())) >= limit:
            break
        if 'kept' in row:
            outcome = _exclude(catalog, row, approval, publications, kept[row['asset']], keepers,
                               apply_changes=apply_changes)
        else:
            outcome = _approve(catalog, row, approval, publications.reserved, apply_changes=apply_changes)
        outcomes.setdefault(outcome, []).append(row['asset'])
    return {'applied': apply_changes, 'list_sha256': checksum, 'label': label,
            'rows': total, 'selected': len(rows),
            'counts': {outcome: len(assets) for outcome, assets in outcomes.items()},
            'assets': outcomes}
