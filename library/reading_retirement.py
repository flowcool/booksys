"""Reversible retirement of a private CBZ after exact reading handoff."""
from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, TYPE_CHECKING
import zipfile

import yaml

from library.admission import admission_path, verify_admission
from library.catalog import Catalog
from library.locking import check_effect
from library.operational_state import CopyOperations
from library.origins import resolve_verified_origin
from library.primitives import LibraryError, LibraryLockBusy, WorkingState, atomic_yaml, lock, sync_dir
from library.publication import Capacity, private_tree, publication_lock, rename_atomic, verify
from library.reader_inputs import FileIdentity, fingerprint, sha256, verify_source_identity
from library.readers import MAX_COMICINFO_BYTES
from library.reading import Record, ReadingPublisher, configured, target_path
from library.reading_journal import JournalCache
from library.reading_names import ADULT_ROOT, FAMILY_ROOTS, path_key
from library.reading_relocation import ReadingRelocation, moves_from
from library.transform import transform_archive

if TYPE_CHECKING:
    from library.source_retirement import SourceRetirement


def retirement_path(root: Path, operation: str) -> Path:
    if not re.fullmatch('[0-9a-f]{32}', operation):
        raise LibraryError('Invalid retirement operation ID')
    directory = root / '.recovery' / 'reading-retirement' / operation
    if any(path.is_symlink() for path in (directory, *directory.parents)):
        raise LibraryError('Symlink in retirement path')
    return directory


def receipt_for(root: Path, admission: dict[str, Any]) -> dict[str, Any] | None:
    receipt = retirement_path(root, admission['operation']) / 'receipt.yaml'
    if receipt.is_symlink():
        raise LibraryError('Symlink in retirement receipt')
    if not receipt.exists():
        return None
    if not receipt.is_file() or receipt.stat().st_size > 2 * MAX_COMICINFO_BYTES:
        raise LibraryError('Invalid retirement receipt')
    try:
        value = yaml.safe_load(receipt.read_bytes())
    except (yaml.YAMLError, RecursionError) as exc:
        raise LibraryError('Invalid retirement receipt') from exc
    asset = value.get('asset') if isinstance(value, dict) else None
    if (not isinstance(asset, str) or not re.fullmatch('[0-9a-f]{64}', asset)
            or value.get('schema') not in (1, 2) or value.get('operation') != admission['operation']
            or value.get('private_target') != admission['target']
            or value.get('manifest') != admission['manifest']
            or not Path(admission['target']).name.endswith('--' + asset + '--' + admission['signature'][:12])):
        raise LibraryError('Retirement receipt does not match admission')
    reading = value.get('reading')
    if (not isinstance(reading, dict) or reading.get('pending') is not False
            or reading.get('asset') != asset or not isinstance(reading.get('sha256'), str)
            or not re.fullmatch('[0-9a-f]{64}', reading['sha256'])
            or (value['schema'] == 1 and reading['sha256'] != admission['manifest']['book.cbz'])
            or not isinstance(reading.get('target'), str) or not isinstance(value.get('origin'), str)):
        raise LibraryError('Retirement receipt does not bind the reading handoff and original')
    target_path(reading['target'])
    try:
        xml = base64.b64decode(value['comicinfo_base64'], validate=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise LibraryError('Retirement receipt ComicInfo is invalid') from exc
    if (len(xml) > MAX_COMICINFO_BYTES
            or hashlib.sha256(xml).hexdigest() != admission['transformation'].get('xml_sha256')):
        raise LibraryError('Retirement receipt ComicInfo does not match admission')
    result: dict[str, Any] = value
    return result


def seal_for(directory: Path, receipt: dict[str, Any]) -> dict[str, Any] | None:
    seal = directory / 'reclaimed.yaml'
    if seal.is_symlink() or (seal.exists() and (not seal.is_file() or seal.stat().st_size > 4096)):
        raise LibraryError('Invalid retirement seal')
    if not seal.exists():
        return None
    try:
        value = yaml.safe_load(seal.read_bytes())
    except (yaml.YAMLError, RecursionError) as exc:
        raise LibraryError('Invalid retirement seal') from exc
    expected = hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()
    if (not isinstance(value, dict) or set(value) != {'schema', 'receipt_sha256', 'origin', 'bytes'}
            or value.get('schema') != 1 or value.get('receipt_sha256') != expected
            or not isinstance(value.get('origin'), str) or type(value.get('bytes')) is not int
            or value['bytes'] <= 0):
        raise LibraryError('Retirement seal does not match the exact reconstruction receipt')
    result: dict[str, Any] = value
    return result


def restore_intent(directory: Path, seal: dict[str, Any], *, create: bool = False) -> bool:
    path = directory / 'restore.yaml'
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size > 4096)):
        raise LibraryError('Invalid retirement restore intent')
    expected = {'schema': 1, 'seal_sha256': hashlib.sha256(json.dumps(seal, sort_keys=True).encode()).hexdigest()}
    if not path.exists():
        if create:
            atomic_yaml(path, expected, exclusive=True)
        return create
    try:
        value = yaml.safe_load(path.read_bytes())
    except (yaml.YAMLError, RecursionError) as exc:
        raise LibraryError('Invalid retirement restore intent') from exc
    if value != expected:
        raise LibraryError('Retirement restore intent does not match the reclaim seal')
    return True


def verify_private_admission(root: Path, path: Path, admission: dict[str, Any]) -> bool:
    """Verify a full or retired admission, returning true when its CBZ is retired."""
    operation = admission['operation']
    if not isinstance(operation, str) or not re.fullmatch('[0-9a-f]{32}', operation):
        raise LibraryError('Invalid retirement operation ID')
    directory = root / '.recovery' / 'reading-retirement' / operation
    retained, private = directory / 'book.cbz', path / 'book.cbz'
    if not directory.exists() and not directory.is_symlink():
        verified_cbz = None
        recorded = admission.get('transformation', {}).get('installed_file_identity')
        if recorded is not None:
            identity = fingerprint(private)
            if list(identity) == recorded:
                verified_cbz = identity, admission['manifest']['book.cbz']
        verify(path, admission['manifest'], verified_cbz=verified_cbz)
        return False
    receipt = receipt_for(root, admission)
    if receipt is None:
        if retained.exists() or retained.is_symlink():
            raise LibraryError('Retired admission CBZ has no valid receipt')
        verify(path, admission['manifest'])
        return False
    seal = seal_for(directory, receipt)
    if retained.is_symlink() or (retained.exists() and (not retained.is_file()
            or sha256(retained) != admission['manifest']['book.cbz'])):
        raise LibraryError('Retired admission CBZ digest changed')
    if private.exists() or private.is_symlink():
        if private.is_symlink() or (retained.exists() and not private.samefile(retained)):
            raise LibraryError('Retirement has two distinct CBZ files')
        if seal is not None and (retained.exists() or not restore_intent(directory, seal)):
            raise LibraryError('Reclaimed admission CBZ has no valid restore intent')
        verify(path, admission['manifest'])
        return seal is not None or retained.exists()
    if seal is None and not retained.exists():
        raise LibraryError('Retired admission CBZ is missing without a reconstruction seal')
    verify(path, {'fiche.md': admission['manifest']['fiche.md']})
    return True


class ReadingRetirement:
    def __init__(self, store: Catalog, reception: Path, root: Path, reading: ReadingPublisher, *,
                 cache: JournalCache | None = None):
        self.cache: JournalCache = {} if cache is None else cache
        self.store, self.reception, self.root, self.reading = store, reception, root, reading
        if any(not path.is_absolute() or path.resolve() != path for path in (reception, root, reading.root)):
            raise LibraryError('Retirement requires absolute roots without symlinks')
        roots = (reception, root, reading.root)
        if any(left.is_relative_to(right) for index, left in enumerate(roots)
               for other, right in enumerate(roots) if index != other):
            raise LibraryError('Retirement requires disjoint source, library and reading roots')
        if reading.state != store.directory:
            raise LibraryError('Retirement must use the library state lock')
        self.operations = CopyOperations(store.backend()._database, 'admission')

    def run(self, asset: str, operation: str, sha: str, *, action: str = 'preview',
            published_sha: str | None = None, sources: SourceRetirement | None = None) -> dict[str, Any]:
        """With sources, a verified published copy replaces the rebuild of a private CBZ whose source goes next."""
        # Automatic retirement reads the current handoff under the same lock as the repair.
        if published_sha is None and action != 'retire-and-reclaim':
            published_sha = sha
        if not all(re.fullmatch('[0-9a-f]{64}', value) for value in (asset, sha)) or (
                published_sha is not None and not re.fullmatch('[0-9a-f]{64}', published_sha)):
            raise LibraryError('Retirement requires exact asset and artifact hashes')
        if action in ('preview', 'reclaim-preview'):
            return self._run(asset, operation, sha, published_sha, action)
        if action not in ('retire', 'restore', 'reclaim', 'rebuild-check', 'retire-and-reclaim'):
            raise LibraryError('Invalid retirement action')
        with publication_lock(self.store.directory, self.root), lock(self.reading.state / 'reading-copy.lock', blocking=False):
            return self._run(asset, operation, sha, published_sha, action,
                             sources if action == 'retire-and-reclaim' else None)

    def _run(self, asset: str, operation: str, sha: str, published_sha: str | None, action: str,
             sources: SourceRetirement | None = None) -> dict[str, Any]:
        directory = retirement_path(self.root, operation)
        self.reading.guard()
        reservations = self.reading.records(cache=self.cache)
        matches = [(issue, row) for issue, row in reservations.items() if row['asset'] == asset]
        if len(matches) != 1 or matches[0][1]['pending']:
            raise LibraryError('Exact completed reading handoff is missing')
        issue, reading = matches[0]
        if published_sha is not None and reading['sha256'] != published_sha:
            raise LibraryError('Exact completed reading handoff is missing')
        published_sha = reading['sha256']
        state = self.store.result_set('admit', {'assets': [asset]})
        admission = state['assets'].get(asset, {}).get('admission', {})
        if (admission.get('operation') != operation or admission.get('status') != 'classified'
                or admission.get('manifest', {}).get('book.cbz') != sha):
            raise LibraryError('Reading handoff does not match the current classified admission')
        verify_admission(self.operations, asset, admission)
        if self.operations.has_nonterminal(asset):
            raise LibraryError('Admission recovery is pending for this asset')
        path = admission_path(self.root, admission['target'])
        receipt = receipt_for(self.root, admission)
        if receipt is not None and receipt['reading'] != reading:
            # The sealed receipt describes the earlier handoff. A completed adult
            # rating move can change its digest without changing that handoff.
            historical = receipt['reading']
            relocation = ReadingRelocation(self.reading, adult=True, cache=self.cache)
            relocated = relocation.state()
            if (historical != {**reading, 'sha256': historical['sha256']}
                    or relocated is None or relocated['phase'] != 'complete'
                    or not any(move.issue == issue and move.tag_adult
                               and move.receipt_sha256 == historical['sha256']
                               for move in relocation.verify_plan(relocated['plan'], reservations))):
                raise LibraryError('Retirement receipt differs from the reading handoff')
        current, retained = path / 'book.cbz', directory / 'book.cbz'
        public = (self._public_copy(issue, reservations)
                  if action == 'retire-and-reclaim' and receipt is None and sha == published_sha else None)
        private = retained if retained.exists() else current
        private_identity = (fingerprint(private) if (public is not None or sources is not None) and private.exists()
                            else None)
        verify_private_admission(self.root, path, admission)
        seal = seal_for(directory, receipt) if receipt is not None else None
        if action in ('reclaim', 'reclaim-preview', 'rebuild-check') and (receipt is None or current.exists()):
            raise LibraryError('Reclaim requires a previously retired private CBZ')
        if action == 'restore' and receipt is None:
            raise LibraryError('Retirement receipt is missing')
        size = seal['bytes'] if seal else (retained if retained.exists() else current).stat().st_size
        result = {'status': 'provisional', 'asset': asset, 'operation': operation, 'sha256': sha,
                  'private_path': str(current), 'recovery_path': str(retained),
                  'retained_bytes': size, 'reclaimed_bytes': 0}
        if not isinstance(state, WorkingState) or state.conflict is None:
            raise LibraryError('Retirement requires scoped catalogue authority')
        conflict = state.conflict
        if action == 'restore' and seal is None:
            self.store.verify_result(state.conflict)
            private_tree(self.root)
            self._move(retained, current)
            verify_private_admission(self.root, path, admission)
            return {**result, 'status': 'restored'}
        if action in ('restore', 'retire', 'retire-and-reclaim') and seal is not None and current.exists():
            if action == 'restore':
                sync_dir(path)
            return {**result, 'status': 'restored', 'retained_bytes': 0}
        if (action in ('reclaim', 'reclaim-preview', 'retire-and-reclaim') and seal is not None
                and not retained.exists()):
            if action != 'reclaim-preview':
                sync_dir(directory)
            return {**result, 'status': 'reclaimed', 'retained_bytes': 0, 'reclaimed_bytes': size}
        proof = sources.published_proof(asset) if sources is not None else None
        public_identity: FileIdentity | None = None
        if proof is not None and proof.public is not None:
            origin_id = proof.sources[0]['origin']
            source, source_identity = proof.source
            public, public_identity = proof.public
        else:
            origin_id, source, source_identity = resolve_verified_origin(
                self.store, self.reception, state, asset, reuse_intake_digest=public is None)
            if public is not None:
                public_identity = verify_source_identity(public, sha)

        def verify_handoff() -> None:
            self.store.verify_result(conflict)
            if public is not None:
                self.reading.guard()
                self.reading.directory(public.parent.parent)
                self.reading.directory(public.parent)
                if fingerprint(public) != public_identity or fingerprint(source) != source_identity:
                    raise LibraryError('Verified reading copy or original changed during retirement')

        def unlink_check() -> Callable[[], None] | None:
            if public is None or private_identity is None:
                return None
            moved = fingerprint(retained)
            # The move can change ctime. Device, inode, size and mtime must survive.
            if moved[:4] != private_identity[:4]:
                raise LibraryError('Private CBZ changed during retirement')

            def verify_before_unlink() -> None:
                verify_handoff()
                if fingerprint(retained) != moved:
                    raise LibraryError('Private CBZ changed during retirement')

            return verify_before_unlink

        result['origin'] = origin_id
        if action in ('reclaim', 'reclaim-preview'):
            result['potential_reclaim_bytes'] = retained.stat().st_blocks * 512
        if action == 'retire' and seal is not None:
            return {**result, 'status': 'reclaimed' if not retained.exists() else 'reclaim_pending'}
        if action in ('preview', 'reclaim-preview'):
            return result
        self.store.verify_result(state.conflict)
        private_tree(self.root)
        recovery = directory.parent.parent
        if not recovery.is_dir() or recovery.stat().st_dev != path.stat().st_dev:
            raise LibraryError('Retirement requires the original private library filesystem')
        if action == 'restore':
            assert seal is not None and receipt is not None
            if retained.exists():
                raise LibraryError('Finish reclaim before restoring from the original')
            xml = base64.b64decode(receipt['comicinfo_base64'], validate=True)
            with self._reconstruct(source, source_identity, xml, asset, sha, size) as rebuilt:
                self.store.verify_result(state.conflict)
                restore_intent(directory, seal, create=True)
                sync_dir(directory)
                rename_atomic(rebuilt, current, private_root=self.root)
            sync_dir(path)
            verify_private_admission(self.root, path, admission)
            return {**result, 'status': 'restored', 'retained_bytes': 0}
        if action in ('reclaim', 'rebuild-check') or (action == 'retire-and-reclaim' and retained.exists()):
            assert receipt is not None
            if public is None:
                xml = base64.b64decode(receipt['comicinfo_base64'], validate=True)
                with self._reconstruct(source, source_identity, xml, asset, sha, size):
                    pass
            verify_handoff()
            if action == 'rebuild-check':
                return {**result, 'status': 'rebuilt_and_verified'}
            if action == 'retire-and-reclaim' and current.exists():
                self._move(current, retained)
            self._reclaim(directory, retained, receipt, origin_id, size, seal, before_unlink=unlink_check())
            verify_private_admission(self.root, path, admission)
            return {**result, 'status': 'reclaimed', 'retained_bytes': 0, 'reclaimed_bytes': size}
        if not retained.exists():
            with zipfile.ZipFile(current) as book, book.open('ComicInfo.xml') as member:
                xml = member.read(MAX_COMICINFO_BYTES + 1)
            if (len(xml) > MAX_COMICINFO_BYTES
                    or hashlib.sha256(xml).hexdigest() != admission['transformation'].get('xml_sha256')):
                raise LibraryError('Retirement XML does not match the admission journal')
            if public is None:
                with self._reconstruct(source, source_identity, xml, asset, sha, size):
                    pass
            self.store.verify_result(conflict)
            if receipt is None:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                receipt = {'schema': 1 if sha == published_sha else 2, 'asset': asset, 'operation': operation,
                    'private_target': admission['target'], 'manifest': admission['manifest'], 'reading': reading,
                    'origin': origin_id, 'comicinfo_base64': base64.b64encode(xml).decode('ascii')}
                if public is not None:
                    receipt['proof_method'] = 'identical_public_cbz' if sha == published_sha else 'published_copy'
                atomic_yaml(directory / 'receipt.yaml', receipt, exclusive=True)
                sync_dir(directory.parent)
                sync_dir(recovery)
        if public is not None:
            verify_handoff()
            if fingerprint(current) != private_identity:
                raise LibraryError('Private CBZ changed during retirement')
        self._move(current, retained)
        if action == 'retire-and-reclaim':
            assert receipt is not None
            self._reclaim(directory, retained, receipt, origin_id, size, seal, before_unlink=unlink_check())
            verify_private_admission(self.root, path, admission)
            return {**result, 'status': 'reclaimed', 'retained_bytes': 0, 'reclaimed_bytes': size}
        verify_private_admission(self.root, path, admission)
        return {**result, 'status': 'retired'}

    def _public_copy(self, issue: str, records: dict[str, Record]) -> Path | None:
        relative = target_path(records[issue]['target'])
        if self.reading.paused or relative.parts[0] == ADULT_ROOT:
            return None
        try:
            locations = self.reading.locations(records, cache=self.cache)
        except LibraryLockBusy:
            return None
        target = path_key(str(relative))
        if issue in locations or sum(
            path_key(locations.get(key, (row['target'], ''))[0]) == target for key, row in records.items()
        ) != 1:
            return None
        if relative.parts[0] == FAMILY_ROOTS['Periodical']:
            relocation = ReadingRelocation(self.reading, adult=True, cache=self.cache).state()
            if relocation and relocation['phase'] == 'complete' and any(
                move.issue == issue for move in moves_from(relocation['plan'], adult=True)
            ):
                return None
        public = self.reading.root / relative
        try:
            ReadingRelocation(self.reading).collision(public)
        except LibraryError:
            return None
        self.reading.directory(public.parent.parent)
        self.reading.directory(public.parent)
        self.reading.check_file(public)
        return public

    @staticmethod
    def _reclaim(directory: Path, retained: Path, receipt: dict[str, Any],
                 origin_id: str, size: int, seal: dict[str, Any] | None, *,
                 before_unlink: Callable[[], None] | None = None) -> None:
        if seal is None:
            atomic_yaml(directory / 'reclaimed.yaml', {'schema': 1, 'bytes': size, 'origin': origin_id,
                'receipt_sha256': hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()},
                exclusive=True)
        sync_dir(directory)
        if before_unlink is not None:
            before_unlink()
        check_effect()
        retained.unlink()
        sync_dir(directory)

    @contextmanager
    def _reconstruct(self, source: Path, source_identity: FileIdentity, xml: bytes, asset: str,
                     sha: str, size: int) -> Iterator[Path]:
        Capacity().check(self.root, size)
        staging = self.root / '.staging'
        if staging.is_symlink() or not staging.is_dir() or staging.stat().st_dev != self.root.stat().st_dev:
            raise LibraryError('Reconstruction requires private staging on the admission filesystem')
        private_tree(staging)
        with tempfile.TemporaryDirectory(prefix='reading-rebuild-', dir=staging) as scratch:
            rebuilt = transform_archive(source, Path(scratch), xml, asset, source_identity=source_identity)
            if rebuilt['artifact_sha256'] != sha:
                raise LibraryError('Original does not reconstruct the exact admitted CBZ')
            yield Path(scratch) / 'book.cbz'

    def _move(self, source: Path, target: Path) -> None:
        if source.exists() and target.exists():
            # An interrupted NFS link/unlink can leave two names for one inode.
            if not source.samefile(target):
                raise LibraryError('Retirement has two distinct CBZ files')
            sync_dir(target.parent)
            check_effect()
            source.unlink()
            sync_dir(source.parent)
        elif source.exists():
            rename_atomic(source, target, private_root=self.root)
        elif target.exists():
            sync_dir(source.parent)
            sync_dir(target.parent)
        else:
            raise LibraryError('Retirement CBZ is missing')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ('state', 'reception', 'library'):
        parser.add_argument('--' + argument, required=True, type=Path)
    parser.add_argument('action', choices=('preview', 'retire', 'restore', 'reclaim-preview', 'reclaim',
                                          'rebuild-check'))
    parser.add_argument('asset')
    parser.add_argument('operation')
    parser.add_argument('sha256')
    parser.add_argument('--published-sha256', help='Published CBZ SHA-256 if it differs from the private CBZ')
    args = parser.parse_args()
    reading = configured(args.state)
    if reading is None:
        parser.error('Reading publication must be configured')
    try:
        result = ReadingRetirement(Catalog(args.state), args.reception, args.library, reading).run(
            args.asset, args.operation, args.sha256, action=args.action, published_sha=args.published_sha256)
    except (LibraryError, OSError, zipfile.BadZipFile, KeyError) as exc:
        parser.exit(1, str(exc) + '\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
