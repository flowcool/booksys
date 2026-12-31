"""Journaled work-level CBZ admission, independent of exact edition selection."""
from __future__ import annotations

from collections.abc import Callable
import hashlib
import html
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

import yaml

from booksys_core.errors import ResultInputsChanged
from library.work_items import WorkWait
from library.bibliographic import equivalent_isbn
from library.catalog import Catalog
from library import content_screen, operator_names
from library.mangaupdates import comicinfo_reference, read_references
from library.operational_state import CopyOperations
from library.origins import source_retired
from library.primitives import ADMISSION_ROOTS, LibraryError, digest, now, sync_dir
from library.publication import Capacity, Publisher, private_tree, publication_lock, rename_atomic, verify
from library.reader_selection import identity, keeps_edition, output_pages, work_comparison
from library.reader_inputs import FileIdentity, fingerprint
from library.transform import build_archive, readback_archive, rewrite_pdf_archive
from library.webtoons import series_key
from library.work_identity import IDENTITY_FIELDS, normalized
from library.xmlmetadata import (comicinfo_categories, effective_series, gtin_preserves_rating,
                                 original_series_count, projected_source_comicinfo, source_category, work_comicinfo)


def work_fields(state: dict[str, Any], key: str) -> dict[str, Any] | None:
    from library.work_identity import accepted_work
    return accepted_work(state['assets'][key])


def eligible(state: dict[str, Any], key: str) -> bool:
    return eligible_asset(state['assets'][key]) and not content_screen.blocked(state, key)


def eligible_asset(asset: dict[str, Any]) -> bool:
    return bool(asset.get('status') == 'validated'
                and not asset.get('contested') and asset.get('disposition') not in ('exclude', 'defer'))


def slug(value: Any) -> str:
    text = re.sub(r'[^\w .-]+', '-', str(value), flags=re.UNICODE).strip(' .-')[:80]
    return text if text and text not in ('.', '..') else 'unknown'


def qualified_gtin(asset: dict[str, Any]) -> str | None:
    from library.series_evidence import METHOD, visible_codes

    result = asset.get('work_result', {})
    work = result.get('work', {})
    conflicts = result.get('field_conflicts', {})
    overrides = asset.get('overrides', {})
    if not asset.get('sha256') or set(conflicts) & {*IDENTITY_FIELDS, 'isbn'}:
        return None
    if any(field in overrides and normalized(overrides[field], field) != normalized(work.get(field), field)
           for field in IDENTITY_FIELDS):
        return None
    if result.get('status') == 'identified':
        code = equivalent_isbn(str(work.get('isbn', '')))
    elif result.get('status') == 'series_identified':
        proof = result.get('series_proof', {})
        ids = proof.get('edition_isbns', [])
        if proof.get('method') != METHOD or 'C' not in proof.get('checks', []) or len(ids) != 1:
            return None
        code = equivalent_isbn(str(ids[0]))
    else:
        return None
    if code is None or not re.fullmatch(r'[0-9]{13}', code) or visible_codes(asset) != {code}:
        return None
    embedded = asset.get('embedded', {})
    assertions = [overrides.get('isbn'), embedded.get('ISBN'), embedded.get('GTIN')]
    other_codes = {value for assertion in assertions if isinstance(assertion, str)
                   and (value := equivalent_isbn(assertion))}
    return code if other_codes <= {code} else None


def projection(state: dict[str, Any], key: str, *,
               references: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    asset = state['assets'][key]
    result = asset.get('work_result', {})
    status = result.get('status')
    if status == 'series_identified' and not asset.get('contested'):
        fields = {field: result['work'][field] for field in ('series', 'number', 'title', 'author', 'publisher')
                  if field in result['work']}
        original = projected_source_comicinfo(asset)
        overrides = asset.get('overrides', {})
        for field, tag in (('manga', 'Manga'), ('age_rating', 'AgeRating')):
            value = overrides.get(field)
            if field not in overrides and field not in result.get('field_conflicts', {}) and original is not None:
                annotation = source_category(original, tag)
                value = annotation.text if annotation is not None else None
            if isinstance(value, str) and value != 'Unknown' and value in comicinfo_categories(tag):
                fields[field] = value
        from library.private_units import CHAPTER_ACCEPTED
        chapter = result.get('reason_code') == CHAPTER_ACCEPTED
        if chapter:
            from library.reading_adult import ADULT_RATING
            fields['age_rating'] = ADULT_RATING
            if original is not None:
                genres = original.findall('Genre')
                if len(genres) == 1 and not len(genres[0]) and not genres[0].attrib and genres[0].text:
                    fields['genres'] = genres[0].text
        signature_inputs = {'asset': key, 'series_identified': fields, 'family': result['work']['family']}
        if chapter:
            signature_inputs['unit'] = 'chapter'
        accepted_series = fields['series'] if 'series' not in result.get('field_conflicts', {}) else None
        original_count = original_series_count(original, accepted_series)
        source_count = original_count.text if original_count is not None else None
        if source_count is not None:
            signature_inputs['source_count'] = source_count
        gtin = qualified_gtin(asset)
        if gtin is not None:
            signature_inputs['gtin'] = gtin
        signature = digest(signature_inputs)
        series_folder = Path('classified') / slug(result['work']['family']) / slug(fields['series'])
        if fields.get('number'):
            series_folder /= slug(fields['number'])
        leaf = 'series--' + key + '--' + signature[:12]
        return {'status': 'classified', 'series_only': True, 'signature': signature, 'source_count': source_count,
                'gtin': gtin,
                'target': str(series_folder / leaf), 'fields': fields, 'fiche_title': fields['series']}
    if status in ('periodical', 'webtoon'):
        fields = {field: result['work'][field] for field in ('series', 'number')}
        if status == 'webtoon' and references:
            fields.update(comicinfo_reference(references.get(series_key(fields['series']), {})))
        signature = digest({'asset': key, status: fields})
        leaf = ('chapter--' if status == 'webtoon' else 'issue--') + key + '--' + signature[:12]
        folder = slug(fields['series'])
        if status == 'webtoon':
            folder = folder.encode()[:240].decode(errors='ignore').rstrip(' .-')
        target = str(Path(ADMISSION_ROOTS[status]) / folder / slug(fields['number']) / leaf)
        return {'status': status, 'signature': signature, 'target': target, 'fields': fields,
                'fiche_title': fields['series'] + ' ' + fields['number']}
    work = work_fields(state, key)
    fields = {**(work or {}), **asset.get('overrides', {})}
    status = 'classified' if work else 'holding'
    signature_inputs = {'asset': key, 'work': work, 'overrides': asset.get('overrides', {})}
    original = projected_source_comicinfo(asset)
    if original is not None:
        if original.find('Volume') is not None:
            signature_inputs['omit_source_volume'] = True
        if (original.find('Count') is not None
                and original_series_count(original, effective_series(work or {}, asset.get('overrides', {}))) is None):
            signature_inputs['omit_unproven_source_count'] = True
        for field, tag in (('manga', 'Manga'), ('age_rating', 'AgeRating')):
            if (field not in fields and field not in (work or {}).get('field_conflicts', {})
                    and original.find(tag) is not None and source_category(original, tag) is None):
                signature_inputs.setdefault('omit_unproven_source_categories', []).append(tag)
    gtin = qualified_gtin(asset) if work and gtin_preserves_rating(original) else None
    if gtin is not None:
        signature_inputs['gtin'] = gtin
    signature = digest(signature_inputs)
    work_title = (work or {}).get('title')
    series_fallback = work.get('series') if work and not work_title else None
    series, number, title = fields.get('series'), fields.get('number'), fields.get('title')
    if work:
        parts = [series, 'T' + str(number).zfill(2) if number is not None and number != '' else None]
        if title != series:
            parts.append(title)
        label = ' - '.join(str(part) for part in parts if part) or 'À identifier'
    else:
        label = (str(number).zfill(4) + ' - ' if number else '') + str(title or 'À identifier')
    safe_label = slug(label)
    if work:
        # Leave room under the filesystem's byte limit for both identity suffixes.
        safe_label = safe_label.encode()[:160].decode(errors='ignore').rstrip(' .-')
    leaf = safe_label + '--' + key + '--' + signature[:12]
    family = str(fields.get('family')) if fields.get('family') in ('BD', 'Manga', 'Comics') else 'Unknown family'
    target = str(Path('classified') / family / slug(fields.get('series') or fields.get('title')) / leaf) if work else str(Path('holding') / leaf)
    return {'status': status, 'signature': signature, 'target': target, 'fields': work or {}, 'gtin': gtin,
            'fiche_title': str(work_title or series_fallback or 'À identifier')}


def current_projection(state: dict[str, Any], key: str, directory: Path) -> dict[str, Any]:
    webtoon = state['assets'][key].get('work_result', {}).get('status') == 'webtoon'
    return projection(state, key, references=read_references(directory) if webtoon else None)


def publication_comicinfo(asset: dict[str, Any], desired: dict[str, Any], key: str) -> bytes:
    fields = desired['fields']
    if desired.get('series_only'):
        return work_comicinfo({}, fields, source_count=desired.get('source_count'), gtin=desired.get('gtin'))
    if desired['status'] in ('periodical', 'webtoon'):
        return work_comicinfo({}, fields)
    notes = 'Booksys; source_asset_sha256=' + key + '; admission=' + desired['status']
    old_notes = asset.get('embedded', {}).get('Notes', '')
    if operator_names.approved(asset):
        # The approval owns these claims. A marked number is not a ComicInfo number.
        number = operator_names.comic_number(asset['work_result'].get('operator_name', {}), fields.get('number'))
        fields = {**fields, 'series': fields.get('series'), 'title': fields.get('title'), 'number': number}
    return work_comicinfo(asset, {**fields, 'notes': str(old_notes) + '\n' + notes}, gtin=desired.get('gtin'))


def admission_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if (path.is_absolute() or '..' in path.parts or not path.parts
            or path.parts[0] not in ADMISSION_ROOTS.values()):
        raise LibraryError('Unsafe admission path')
    target = root / path
    if any(p.is_symlink() for p in (target, *target.parents)):
        raise LibraryError('Symlink in admission path')
    return target


def verify_admission(operations: CopyOperations, key: str, admission: dict[str, Any]) -> None:
    committed = operations.admission(key, admission['operation'])
    if committed is None or committed != admission:
        raise LibraryError('Reader copy differs from its committed operation')


class AdmissionRecovery(Publisher):
    """Read back retained admission journals without opening reception assets."""

    def target_path(self, relative: str) -> Path:
        return admission_path(self.root, relative)

    def verify_committed(self, path: Path, admission: dict[str, Any]) -> bool:
        from library.reading_retirement import verify_private_admission

        return verify_private_admission(self.root, path, admission)

    def prepare_parent(self, target: Path) -> None:
        for length in range(1, len(target.parent.relative_to(self.root).parts) + 1):
            (self.root.joinpath(*target.parent.relative_to(self.root).parts[:length])).mkdir(mode=0o700, exist_ok=True)

    def commit(self, operation: dict[str, Any], *, recover_stale: bool = False,
               verified_cbz: tuple[FileIdentity, str] | None = None) -> None:
        target = self.target_path(operation['target'])
        verify(target, operation['manifest'], verified_cbz=verified_cbz)
        state = self.store.working_set('admit', {'assets': [operation['asset']]})
        current = state['assets'][operation['asset']].get('admission')
        if current and current['operation'] == operation['id']:
            self.transition(operation, 'committed')
            return
        if operation.get('conflict'):
            try:
                self.store.verify_result(operation['conflict'])
            except ResultInputsChanged:
                if not recover_stale:
                    raise
                self._interrupt_published(operation, target)
                return
            from library.primitives import WorkingState
            if not isinstance(state, WorkingState):
                raise LibraryError('Scoped operation requires PostgreSQL working set')
            state.conflict = operation['conflict']
        elif state['revision'] != operation['catalogue_revision']:
            raise LibraryError('Admission catalogue changed; preserve journal for reconciliation')
        if current != operation['previous']:
            raise LibraryError('Admission ownership changed')
        if current:
            previous = self.target_path(current['target'])
            recovery = self.recovery / operation['id']
            if previous.exists() and not recovery.exists():
                self.verify_committed(previous, current)
                rename_atomic(previous, recovery, private_root=self.root)
            elif previous.exists() or not recovery.exists():
                raise LibraryError('Admission recovery divergence')
            self.verify_committed(recovery, current)
        asset = state['assets'][operation['asset']]
        asset['admission'] = {
            key: operation[key] for key in ('target', 'manifest', 'signature', 'status', 'transformation')}
        asset['admission']['operation'] = operation['id']
        asset.pop('reader_selection', None)
        if operation.get('reader_selection'):
            asset['reader_selection'] = operation['reader_selection']
        self._terminal(operation,self.store.prepare(state))

    def _retain_unadmitted(self, op: dict[str, Any], target: Path, retained: Path) -> None:
        if target.exists():
            if retained.exists() or retained.is_symlink():
                raise LibraryError('Unadmitted recovery target already exists')
            # commit() verified the exposed bytes before attempting catalogue readback.
            rename_atomic(target, retained, private_root=self.root)
            verify(retained, op['manifest'])
            return
        verify(retained, op['manifest'])
        # The earlier rename may have stopped before syncing the directories.
        if target.parent.exists():
            sync_dir(target.parent)
        sync_dir(retained.parent)

    def _interrupt_published(self, op: dict[str, Any], target: Path) -> None:
        try:
            if not re.fullmatch('[0-9a-f]{32}', op['id']):
                raise LibraryError('Invalid admission operation ID')
            recovery = self.recovery / op['id']
            retained = self.recovery / (op['id'] + '-unadmitted')
            exposed = target.exists()
            if not exposed and not (retained.exists() or retained.is_symlink()):
                raise LibraryError('Published admission target is missing')
            asset = self.store.get('assets', op['asset'])
            if asset is None:
                raise LibraryError('Admission asset is missing')
            current = asset.get('admission')
            if current != op.get('previous'):
                raise LibraryError('Admission ownership changed')
            recovery_exists = recovery.exists() or recovery.is_symlink()
            if current is None and op['status'] in ('holding', 'classified') and op['previous'] is None:
                if recovery_exists:
                    raise LibraryError('Unexpected previous admission recovery')
                self._retain_unadmitted(op, target, retained)
            else:
                if not current:
                    raise LibraryError('Previous admission is missing')
                if current.get('operation') == op['id']:
                    raise LibraryError('Catalogue already owns the published admission')
                previous_target = current.get('target')
                if not isinstance(previous_target, str) or not previous_target:
                    raise LibraryError('Previous admission target is missing from the journal')
                previous_manifest = current.get('manifest')
                if not isinstance(previous_manifest, dict) or not previous_manifest:
                    raise LibraryError('Previous admission manifest is missing or invalid')
                previous = self.target_path(previous_target)
                if previous == target:
                    raise LibraryError('Previous admission owns the published target')
                previous_exists = previous.exists()
                if previous_exists and recovery_exists:
                    raise LibraryError('Admission recovery divergence')
                if not previous_exists and not recovery_exists:
                    raise LibraryError('Previous admission target is missing')
                try:
                    self.verify_committed(recovery if recovery_exists else previous, current)
                except (LibraryError, OSError) as exc:
                    location = 'recovery' if recovery_exists else 'target'
                    raise LibraryError(f'Previous admission {location} failed verification: {exc}') from exc
                self._retain_unadmitted(op, target, retained)
                if recovery_exists:
                    self.prepare_parent(previous)
                    # Persist any recreated parents before moving the catalogue owner's copy.
                    for parent in previous.parents:
                        sync_dir(parent)
                        if parent == self.root:
                            break
                    rename_atomic(recovery, previous, private_root=self.root)
                    self.verify_committed(previous, current)
                elif not exposed:
                    # The restore may have stopped before syncing its destination.
                    sync_dir(previous.parent)
        except (LibraryError, OSError) as exc:
            raise LibraryError(f"Cannot roll back admission journal {op['id']} ({op['phase']}): {exc}") from exc
        self.transition(op, 'interrupted')

    def reconcile_operation(self, op: dict[str, Any]) -> None:
        if op['phase'] == 'interrupted':
            return
        state = self.store.working_set('admit', {'assets': [op['asset']]}, media=False)
        if op['asset'] in state['assets'] and content_screen.blocked(state, op['asset']):
            # Never complete an old copy intent for screened material. Retain its bytes.
            if op['phase'] not in ('committed', 'capacity_aborted'):
                self.transition(op, 'interrupted')
            return
        target = self.target_path(op['target'])
        if op['phase'] == 'committed':
            asset = state['assets'].get(op['asset'], {})
            if operator_names.duplicate(asset) and source_retired(asset):
                return  # Source retirement deletes the private CBZ of an operator duplicate.
            current = asset.get('admission', {})
            if current.get('operation') == op['id']:
                self.verify_committed(target, {**op, 'operation': op['id']})
            return
        verified_cbz = None
        if not target.exists() and op['phase'] in ('prepared', 'verified'):
            if op.get('conflict'):
                try:
                    self.store.verify_result(op['conflict'])
                except ResultInputsChanged:
                    # Nothing was exposed. Preserve the old token and bytes;
                    # a fresh operation must regenerate from current inputs.
                    verify(self.staging / op['id'], op['manifest'])
                    if target.exists():
                        raise LibraryError('Admission target appeared during recovery')
                    self.transition(op, 'interrupted')
                    return
            stage = self.staging / op['id']
            cbz = stage / 'book.cbz'
            before = fingerprint(cbz)
            verify(stage, op['manifest'])
            if fingerprint(cbz) != before:
                raise LibraryError('Staged CBZ changed during recovery readback')
            verified_cbz = before, op['manifest']['book.cbz']
            self.prepare_parent(target)
            private_tree(self.root)
            self.capacity.check(self.root, 0)
            with content_screen.publication_clear(self.store, op['asset']):
                rename_atomic(stage, target, private_root=self.root)
        status = op.get('status')
        previous = op.get('previous')
        recover_stale = (op['phase'] == 'published' and bool(op.get('conflict'))
                         and (status == 'classified' or (status == 'periodical' and bool(previous))
                              or (status == 'holding' and 'previous' in op)))
        if target.exists():
            self.commit(op, recover_stale=recover_stale, verified_cbz=verified_cbz)
        elif recover_stale:
            self._interrupt_published(op, target)
        elif op['phase'] == 'published':
            raise LibraryError(f"Published admission target is missing for journal {op['id']}")
        elif op['phase'] in ('intent', 'transforming'):
            # The exposed destination is absent. Keep every operation-owned
            # partial, retire this intent, and let domain retry accounting
            # authorize a fresh conversion. Never reuse unverified output.
            self.transition(op, 'interrupted')
        else:
            raise LibraryError('Interrupted admission requires recovery: ' + op['id'])


def settle_pending_classified(store: Catalog, root: Path, operations: CopyOperations, *,
                              capacity: Capacity | None = None) -> bool:
    """Read back classified journals under the caller's lock before reusing a snapshot."""
    pending = operations.pending_classified_records()
    if not pending:
        return False
    # Commit recovered journals now. The caller can defer only its own result
    # to the worker's task completion transaction.
    recovery = AdmissionRecovery(store, root.resolve(), capacity=capacity)
    failures: dict[str, Exception] = {}
    for op in pending:
        try:
            recovery.operation_applies(op, op['asset'])
            recovery.reconcile_operation(op)
        except (LibraryError, OSError, KeyError, TypeError) as exc:
            failures[op['id']] = exc
    remaining = operations.pending_classified_records()
    if remaining:
        op = remaining[0]
        failure = failures.get(op['id'])
        reason = str(failure) if failure is not None else 'Publication readback is still pending'
        raise WorkWait(
            f"Classified admission journal {op['id']} ({op['phase']}): {reason}",
            reason='copy_readback_pending') from failure
    return True


class AdmissionPublisher(AdmissionRecovery):
    def __init__(self, store: Catalog, reception: Path, root: Path, *, isolated: bool = False, lab: bool = False,
                 capacity: Capacity | None = None,
                 fault: Callable[[str, dict[str, Any]], None] = lambda *_: None,
                 exclusive: bool = False, local_recovery: bool = False, prepared: list[Any] | None = None):
        self.reception, self.isolated, self.local_recovery = reception.resolve(), isolated, local_recovery
        resolved_root = root.resolve()
        if local_recovery and store.backend() is None:
            raise LibraryError('Local recovery requires scoped PostgreSQL authority')
        if resolved_root.is_relative_to(self.reception) or self.reception.is_relative_to(resolved_root):
            raise LibraryError('Library and reception must be disjoint')
        if isolated and (resolved_root.is_relative_to(Path('/data/booksys')) or
                         self.reception.is_relative_to(Path('/data/booksys'))):
            raise LibraryError('Isolated mode refuses live Booksys data')
        if lab:
            from library.runtime import lab_preflight
            if isolated:
                raise LibraryError('Lab and isolated modes are mutually exclusive')
            lab_preflight(reception, root, store.directory)
        if not (isolated or lab) and not exclusive:
            raise LibraryError('Runtime preflight must establish dedicated writer exclusivity')
        super().__init__(store, resolved_root, capacity=capacity, fault=fault, prepared=prepared)

    def resolve_origin(self, state: dict[str, Any], asset_id: str) -> tuple[Path, FileIdentity]:
        from library.origins import resolve_verified_origin
        _, path, identity = resolve_verified_origin(self.store, self.reception, state, asset_id)
        return path, identity

    def load_operation(self, operation_id: str) -> dict[str, Any]:
        if not re.fullmatch('[0-9a-f]{32}', operation_id):
            raise LibraryError('Invalid admission operation ID')
        value=self.operations.get(operation_id)
        if value is None:
            raise LibraryError('Admission operation authority unavailable')
        if (value.get('schema') != 1 or value.get('id') != operation_id or value.get('kind') != 'admission'
                or not re.fullmatch('[0-9a-f]{64}', str(value.get('asset', '')))
                or set(value.get('manifest', {})) != {'book.cbz', 'fiche.md'}):
            raise LibraryError('Invalid admission journal')
        self.target_path(value['target'])
        # The terminal transaction adds discovery metadata outside the copy result.
        return {key: field for key, field in value.items() if key != 'committed_at'}

    def select_reader_copy(self, state: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any] | None:
        key = operation['asset']
        incoming = identity(state['assets'][key])
        if not incoming:
            return None
        pages = output_pages(key, operation)
        review = ''
        for peer, other_identity in self.store.backend().classified_identities():
            if peer == key:
                continue
            lead, _ = work_comparison(incoming, other_identity)
            if not lead:
                continue
            # The operator wants an approved copy read when reading never publishes its peer.
            if operator_names.approved(state['assets'][key]) and operator_names.never_read(self.store, peer):
                continue
            compared = self.store.result_set('admit', {'assets': [key, peer]})
            if operation['conflict']:
                self.store.verify_result(operation['conflict'])
            else:
                raise LibraryError('Reader selection requires scoped catalogue authority')
            other = compared['assets'][peer]
            current = other.get('admission', {})
            default = identity(other)
            _, same_work = work_comparison(incoming, default)
            if not same_work:
                review = 'work_unconfirmed'
                continue
            if not keeps_edition(incoming, default):
                review = 'distinct_edition'
                continue
            previous = output_pages(peer, current)
            if not pages or not previous or current.get('status') != 'classified':
                review = 'pages_unavailable'
                continue
            if pages != previous:
                # The reading worker can resolve a page difference, but not another peer's hold.
                if not review:
                    review = 'pages_differ'
                continue
            try:
                verify_admission(self.operations, peer, current)
                self.verify_committed(self.target_path(current['target']), current)
            except (LibraryError, OSError):
                review = 'copy_unverified'
                continue
            selected = {'signature': operation['signature'], 'duplicate_of': peer,
                        'default_operation': current['operation'], 'operation': operation['id']}
            compared['assets'][key]['reader_selection'] = selected
            operation['reader_selection'] = selected
            self._terminal(operation, self.store.prepare(compared))
            return selected
        if review:
            operation['reader_selection'] = {'signature': operation['signature'], 'review': review}
        return None

    def reconcile(self, *, locked: bool = False, asset: str | None = None) -> list[dict[str, Any]]:
        if not locked:
            with publication_lock(self.store.directory, self.root):
                return self.reconcile(locked=True, asset=asset)
        operations = (self.operations.records() if asset is None
                      else self.operations.for_asset(asset, self.operation_applies))
        for op in sorted(operations, key=lambda value: (value['phase'] == 'committed', value['created_at'])):
            self.reconcile_operation(op)
            if self.prepared:
                # The catalogue still names the replaced copy until the caller commits this result.
                return operations
        entries = (self.store.records('assets') if asset is None
                   else [(asset, self.store.backend().get('assets', asset, media=False) or {})])
        for key, entry in entries:
            current = entry.get('admission')
            if current and not any(op['id'] == current['operation'] and op['asset'] == key for op in operations):
                raise LibraryError('Admission journal missing')
            if current and eligible(self.store.working_set('admit', {'assets': [key]}), key):
                self.verify_committed(self.target_path(current['target']), current)
        return operations

    def publish_asset(self, key: str, *, expected_signature: str | None = None) -> dict[str, Any]:
        with publication_lock(self.store.directory, self.root):
            self.reconcile(locked=True, asset=key if self.local_recovery else None)
            if self.prepared:
                return dict(self.prepared[-1].completions[-1].value)
            while True:
                state = self.store.result_set('admit', {'assets': [key]}, media=False)
                if content_screen.blocked(state, key):
                    raise content_screen.ScreenedPublication()
                if not eligible_asset(state['assets'][key]):
                    raise LibraryError('Asset is not eligible for work admission')
                asset = state['assets'][key]
                desired = current_projection(state, key, self.store.directory)
                if expected_signature is not None and desired['signature'] != expected_signature:
                    raise ResultInputsChanged('Copy inputs changed after discovery')
                current = asset.get('admission')
                if current and (current['signature'] == desired['signature'] or
                                self.verify_committed(self.target_path(current['target']), current)):
                    return self.load_operation(current['operation'])
                selection: dict[str, Any] = asset.get('reader_selection', {})
                if selection.get('signature') == desired['signature'] and selection.get('duplicate_of'):
                    return selection
                if desired['status'] != 'classified' or not settle_pending_classified(
                        self.store, self.root, self.operations, capacity=self.capacity):
                    break
            compare = (not current or current['status'] == 'holding') and desired['status'] == 'classified'
            compare = compare and bool(identity(asset))
            source, source_identity = self.resolve_origin(state, key)
            target = self.target_path(desired['target'])
            if target.exists():
                raise LibraryError('Unmanaged admission target')
            evidence = {'asset': key, 'status': desired['status'],
                        'work': asset.get('work_result'), 'origins': [state['origins'][oid] for oid in asset['origins']]}
            fiche = ('# ' + html.escape(desired['fiche_title']) +
                     '\n\n<pre>' + html.escape(json.dumps(evidence, ensure_ascii=False, indent=2)) + '</pre>\n').encode()
            xml = publication_comicinfo(asset, desired, key)
            required = (2*1024**3 if asset['format'] == 'pdf' else sum(p['size'] for p in asset.get('page_manifest', []))) + len(fiche) + 8*1024**2
            self.capacity.check(self.root, required)
            op: dict[str, Any] = {'schema': 1, 'id': uuid.uuid4().hex, 'kind': 'admission',
                'asset': key, **{k: desired[k] for k in ('target', 'signature', 'status')},
                'manifest': {'book.cbz': '', 'fiche.md': hashlib.sha256(fiche).hexdigest()},
                'catalogue_revision': state['revision'], 'conflict': getattr(state, 'conflict', None), 'previous': current, 'created_at': now()}
            self.transition(op, 'intent')
            stage = self.staging/op['id']
            converted = self.staging/(op['id']+'-transform')
            stage.mkdir(mode=0o700); converted.mkdir(mode=0o700)
            self.transition(op, 'transforming')
            result = None
            if (asset['format'] == 'pdf' and current and current['status'] == 'holding'
                    and self.operations.admission(key, current['operation']) == current):
                if fingerprint(source) != source_identity or any(p.is_symlink() for p in source.parents):
                    raise LibraryError('Admission source changed before transformation')
                self.check_capacity(op, len(fiche))
                result = rewrite_pdf_archive(self.target_path(current['target']) / 'book.cbz', converted, xml,
                                             current['manifest']['book.cbz'], current['transformation'], key)
                self.check_capacity(op, len(fiche))
            reused = result is not None
            if result is None:
                result = build_archive(source, converted, xml, key, source_identity=source_identity,
                    check_capacity=lambda: self.check_capacity(op, len(fiche)))
            if ((asset['format'] != 'pdf' and result['page_manifest'] != asset.get('page_manifest'))
                    or result['pages'] != asset['pages']):
                raise LibraryError('Admission pages differ from the intake proof')
            cbz = stage / 'book.cbz'
            rename_atomic(converted / 'book.cbz', cbz)
            converted.rmdir()
            installed_identity = readback_archive(cbz, result, verified_pages=reused)
            if fingerprint(source) != source_identity or any(p.is_symlink() for p in source.parents):
                raise LibraryError('Admission source changed before publication')
            verified_cbz = installed_identity, result['artifact_sha256']
            result['installed_file_identity'] = list(installed_identity)
            op['transformation'] = result
            op['manifest']['book.cbz'] = result['artifact_sha256']
            if compare:
                selected = self.select_reader_copy(state, op)
                if selected is not None:
                    cbz.unlink()
                    stage.rmdir()
                    sync_dir(self.staging)
                    return selected
            with (stage/'fiche.md').open('xb') as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(fiche); handle.flush(); os.fsync(handle.fileno())
            sync_dir(stage)
            self.transition(op, 'prepared')
            verify(stage, op['manifest'], verified_cbz=verified_cbz)
            if op.get('conflict'):
                self.store.verify_result(op['conflict'])
            elif self.store.revision != state['revision']:
                raise LibraryError('Catalogue changed during admission')
            self.prepare_parent(target)
            private_tree(self.root)
            self.capacity.check(self.root, 0)
            self.transition(op, 'verified')
            if fingerprint(cbz) != installed_identity:
                raise LibraryError('Staged CBZ changed before publication')
            with content_screen.publication_clear(self.store, op['asset']):
                rename_atomic(stage, target, private_root=self.root)
            self.fault('after_substitution', op)
            self.transition(op, 'published')
            self.commit(op, verified_cbz=verified_cbz)
            return op
