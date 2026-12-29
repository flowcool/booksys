"""Operator-approved names: an exception to catalogue proof, limited to BD_X18."""
from __future__ import annotations

import csv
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
COLUMNS = frozenset(('decision', 'nom_final', 'auteur', 'serie', 'tome', 'chapitre', 'titre', 'asset'))
IDENTIFIED = ('identified', 'series_identified', 'periodical', 'webtoon')
MAX_LIST_BYTES = 8 * 1024**2
MAX_LABEL = 200
HASH = re.compile('[0-9a-f]{64}')


def approved(asset: dict[str, Any]) -> bool:
    """An approval is final: automatic identification must not replace it."""
    return bool((asset.get('work_result') or {}).get('reason_code') == REASON)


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
    """Validate the whole list before any write. Return its digest, size and approved rows."""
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
    approved_rows = []
    for line, row in enumerate(rows, 2):
        asset = row['asset']
        if asset and asset in assets:
            raise LibraryError(f'Approval list line {line} repeats an asset')
        assets.add(asset)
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
        approved_rows.append({'asset': asset, 'author': row['auteur'], 'proof': proof})
    return hashlib.sha256(raw).hexdigest(), len(rows), approved_rows


def _claimed(catalog: Catalog, asset: str) -> bool:
    from library.operational_state import CopyOperations

    database = catalog.backend()._database
    if CopyOperations(database, 'admission').has_nonterminal(asset):
        return True
    with database.connection() as db:
        return db.execute("SELECT 1 FROM work_items WHERE item=%s AND state='claimed'",
                          (asset,)).fetchone() is not None


def _published_assets(catalog: Catalog) -> set[str]:
    from library.reading import configured

    publisher = configured(catalog.directory)
    if publisher is None:
        return set()
    publisher.guard()
    return {record['asset'] for record in publisher.records().values()}


def _approve(catalog: Catalog, row: dict[str, Any], approval: dict[str, str],
             published: set[str], *, apply_changes: bool) -> str:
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
    if apply_changes:
        try:
            catalog.save(state, expected=state['revision'])
        except ResultInputsChanged:
            return 'inputs_changed'
    return 'approved'


def approve_names(catalog: Catalog, path: Path, label: str, *, limit: int | None = None,
                  apply_changes: bool) -> dict[str, Any]:
    """Record approved names. Discovery then schedules the ordinary copy and reading work."""
    label = label.strip()
    if not label or len(label) > MAX_LABEL:
        raise LibraryError('Approval requires a short label')
    if limit is not None and limit < 1:
        raise LibraryError('Approval limit must be positive')
    checksum, total, rows = read_list(path)
    approval = {'list_sha256': checksum, 'label': label}
    published = _published_assets(catalog)
    outcomes: dict[str, list[str]] = {}
    for row in rows:
        if limit is not None and len(outcomes.get('approved', ())) >= limit:
            break
        outcome = _approve(catalog, row, approval, published, apply_changes=apply_changes)
        outcomes.setdefault(outcome, []).append(row['asset'])
    return {'applied': apply_changes, 'list_sha256': checksum, 'label': label,
            'rows': total, 'selected': len(rows),
            'counts': {outcome: len(assets) for outcome, assets in outcomes.items()},
            'assets': outcomes}
