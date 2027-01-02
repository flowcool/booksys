"""Receive tracked downloads and read-only external comic origins."""
from __future__ import annotations

from pathlib import Path
from datetime import datetime
import copy
import os
import shutil
import time
from collections.abc import Callable, Iterator
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit

from booksys_core.errors import ResultInputsChanged
from library.catalog import Catalog
from library.multipart_model import is_multipart
from library.origins import TelegramSourceUnavailable, archive_source_stamp, external_source_path, is_archive_origin
from library.store import Change, PreparedResult
from library.primitives import TABLES, LibraryError, WorkingState, digest, now
from library.reader_inputs import SOURCE_UNAVAILABLE_ERRNOS, same_file_identity
from library.readers import refresh_intake_barcode, GENERIC_ARCHIVE_SUFFIXES, MAX_FILE, inspect_file, fingerprint, sha256, READER_POLICY


from library.reception import reception_path as reception_path

if TYPE_CHECKING:
    from library.postgres import DeadlineConnection
    from library.stage_model import Obligation

EXTERNAL_ROOT = Path(os.environ.get('BOOKSYS_ORIGINALS_ROOT', '/data/booksys/comics-originals'))
GENERIC_ARCHIVE_POLICY = 'generic-image-archive-1'
_REVISION_PREFIX = 'intake-v2-'


def decoder_readiness() -> str:
    """Installation/removal of a required native decoder is an explicit recovery input."""
    return digest({tool: shutil.which(tool) is not None for tool in ('unrar', 'pdfimages', 'pdftoppm')})


def _temporary_reader_failure(reason: str) -> bool:
    return any(text in reason.lower() for text in (
        'isolated reader failed', 'isolated bundle worker failed', 'cannot create isolated bundle engine',
        'resource limit exceeded', 'timed out', 'wall limit', 'reader policy differs',
        'decoder failed', 'decoder unavailable', 'support unavailable', 'timeoutexpired',
        'timeouterror', 'memoryerror', 'filenotfounderror'))


def retry_at(origin: dict[str, Any], *, bundle: bool = False) -> float | None:
    """A finite retry deadline is scheduling state, never an input revision."""
    if origin.get('availability') not in ('pending', 'rejected'):
        return None
    prefix = 'bundle' if bundle else 'intake'
    if _temporary_reader_failure(origin.get('reason', '')) and 0 < int(origin.get(prefix + '_attempts', 0)) < 3:
        return float(origin.get(prefix + '_next_attempt', 0))
    return None


def _intake_inputs(root: Path, package: dict[str, Any]) -> dict[str, Any]:
    """Only external inputs can reopen intake; saved outcomes never fence its claim."""
    from library.bundle_worker import POLICY as BUNDLE_POLICY
    files = []
    for item in package.get('links', []):
        record = {key: item.get(key) for key in ('fid', 'name', 'status', 'size', 'input_folder')}
        if type(item.get('status')) is int and item['status'] == 0:
            name = item['name']
            if Path(name).suffix.lower() in GENERIC_ARCHIVE_SUFFIXES and not is_multipart(name):
                record['generic_archive'] = GENERIC_ARCHIVE_POLICY
            try:
                record['fingerprint'] = list(fingerprint(reception_path(root,
                    item.get('input_folder', package['folder']), item['name'])))
            except (LibraryError, OSError) as exc:
                record['fingerprint'] = type(exc).__name__
        files.append(record)
    return {'package': {key: package.get(key) for key in ('pid', 'name', 'folder', 'retirement')},
            'files': files, 'reader': READER_POLICY, 'bundle': BUNDLE_POLICY,
            'decoder_readiness': decoder_readiness()}


def _signature(inputs: dict[str, Any], devices: dict[tuple[int, int], int] | None = None) -> str:
    pid = inputs['package']['pid']
    files = []
    for record in inputs['files']:
        stamp = record.get('fingerprint')
        if isinstance(stamp, list):
            # NFS st_dev identifies a client superblock. The inode and timestamps
            # still distinguish writes and replacements within the same export.
            identity = stamp[1:]
            if devices is not None:
                identity.insert(0, devices.get((pid, record['fid']), stamp[0]))
            record = {**record, 'fingerprint': identity}
        files.append(record)
    return digest({**inputs, 'files': files})


def intake_signature(root: Path, package: dict[str, Any]) -> str:
    return _signature(_intake_inputs(root, package))


def intake_revision(
    root: Path, packages: list[dict[str, Any]], source: str, *, retired_recovery: bool = False,
) -> tuple[str, Callable[[DeadlineConnection, str], bool]]:
    """Build the current source revision and check legacy rows on demand."""
    inputs = [_intake_inputs(root, package) for package in sorted(packages, key=lambda p: p['pid'])]
    signatures = [_signature(package) for package in inputs]
    revision = _REVISION_PREFIX + digest({'retained_packages': signatures} if retired_recovery else signatures)

    def matches_previous(db: DeadlineConnection, previous: str) -> bool:
        if retired_recovery or previous.startswith(_REVISION_PREFIX):
            return False
        if previous == digest([_signature(package, {}) for package in inputs]):
            return True
        # Try the last device recorded by intake, keeping every other part of
        # the signature live. The legacy digest must still match in full.
        origins = {}
        for package in inputs:
            pid = package['package']['pid']
            for record in package['files']:
                if isinstance(record.get('fingerprint'), list):
                    fid = record['fid']
                    origins[digest({'source': source, 'pid': pid, 'fid': fid})] = (pid, fid)
        if not origins:
            return False
        devices = {origins[oid]: device for oid, device in db.execute(
            'SELECT origin,device FROM origin_fingerprint WHERE origin=ANY(%s)', (list(origins),))}
        return bool(devices) and previous == digest([_signature(package, devices) for package in inputs])

    return revision, matches_previous


def external_origins(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    def fail(error: OSError) -> None:
        raise error
    visited = 0
    for folder, directories, files in os.walk(root, onerror=fail):
        directories[:] = [name for name in directories if name not in ('booksys', '@eaDir')
                          and not (name == 'telegram-archive' and Path(folder) == root)
                          and not name.startswith('ug-tmp') and not (Path(folder)/name).is_symlink()]
        visited += len(directories) + len(files)
        if visited > 4096:
            raise LibraryError('External originals scan capacity exceeded')
        for name in files:
            if (name.startswith('ug-tmp') or (Path(folder)/name).is_symlink()
                    or Path(name).suffix.lower() not in ('.cbz', '.cbr', '.cb7', '.pdf')):
                continue
            relative = (Path(folder)/name).relative_to(root)
            path = reception_path(root, str(relative.parent), name)
            stamp = fingerprint(path)
            identity = {'external': str(relative), 'size': stamp[2], 'mtime_ns': stamp[3]}
            yield digest(identity), {'source': 'external:' + str(relative), 'pid': None, 'fid': None,
                'path': str(relative), 'size': stamp[2], 'mtime_ns': stamp[3], 'sha256': None,
                'availability': 'pending'}


def _affected_assets(state: dict[str, Any], change: Change) -> set[str]:
    origins = change.upserts.get('origins', {})
    return set(change.upserts.get('assets', {})) | {
        key for key, asset in state['assets'].items()
        if any(oid in origins or state['origins'][oid].get('parent_origin') in origins
               for oid in asset['origins'])
    }


def _prepare_intake(store: Catalog, state: dict[str, Any], at: datetime | None,
                    successors: list[Obligation] | None, *, saved: set[str] | None = None) -> PreparedResult:
    prepared = store.prepare(state)
    if successors is not None and at is not None:
        from library.business_stages import BusinessStages
        from library.mangaupdates import read_references
        from library.work_stages import work_stages

        keys = _affected_assets(state, prepared.change)
        if saved:
            keys.update(saved.intersection(state['assets']))
        stages = work_stages()
        references = None
        for key in sorted(keys):
            if references is None and state['assets'][key].get('work_result', {}).get('status') == 'webtoon':
                references = read_references(store.directory)
            successors.extend(item for item in BusinessStages.obligations(state, key, now=at, references=references)
                              if item.stage in stages)
    return prepared


def receive_external(store: Catalog, oid: str, *, at: datetime | None = None,
                     successors: list[Obligation] | None = None) -> PreparedResult:
    origin = store.get('origins', oid)
    if origin is None or not origin['source'].startswith('external:'):
        raise LibraryError('External origin is missing')
    readiness = decoder_readiness()
    relative = Path(origin['path'])
    archive = is_archive_origin(origin)
    if archive:
        path, stamp = archive_source_stamp(origin)
    else:
        path = external_source_path(origin)
        stamp = fingerprint(path)
    telegram = origin.get('telegram')
    if telegram is not None:
        if stamp[2] != origin['size']:
            raise LibraryError('Telegram file size changed since submission')
    elif digest({'external': str(relative), 'size': stamp[2], 'mtime_ns': stamp[3]}) != oid:
        raise LibraryError('External origin bytes changed since discovery')
    generic_archive = path.suffix.lower() in GENERIC_ARCHIVE_SUFFIXES
    try:
        result = inspect_file(path, barcode=True,
                              expected_sha256=telegram['sha256'] if archive and telegram is not None else None)
        if (telegram is not None and generic_archive and (result['status'] == 'bundle' or (
                result['status'] == 'pending' and 'Nested container' in result.get('reason', '')))):
            from library.bundle_worker import MAX_SOURCE
            from library.bundles import record_bundle, retain
            try:
                directory, manifest = retain(path, store.directory, expected_sha256=telegram['sha256'])
            except LibraryError as exc:
                if stamp[2] <= MAX_SOURCE and (sha256(path) != telegram['sha256'] or fingerprint(path) != stamp):
                    raise LibraryError('Telegram file bytes changed since submission') from exc
                result = {'status': 'rejected', 'reason': str(exc), 'reader_policy': READER_POLICY}
            else:
                if fingerprint(path) != stamp:
                    raise LibraryError('Telegram file bytes changed since submission')
                if manifest['status'] == 'pending':
                    result = {**manifest, 'reader_policy': READER_POLICY}
                else:
                    members = [member for member in manifest['members'] if member['kind'] == 'comic']
                    refs = {'origins': [oid, *(digest({'parent_origin': oid, 'member': member['member']})
                                              for member in members)],
                            'assets': [member['sha256'] for member in members]}
                    state = store.result_set('retire', refs, media=False)
                    if state['origins'].get(oid) != origin:
                        raise LibraryError('External origin changed during bundle intake')
                    record_bundle(state, directory, manifest, oid, origin,
                                  {'title': Path(telegram['original_name']).stem}, stamp=list(stamp))
                    return _prepare_intake(store, state, at, successors)
        elif telegram is not None and (generic_archive or not (archive and stamp[2] > MAX_FILE)):
            inspected_hash = result.get('sha256') or sha256(path)
            if inspected_hash != telegram['sha256'] or fingerprint(path) != stamp:
                raise LibraryError('Telegram file bytes changed since submission')
    except OSError as exc:
        if archive and exc.errno in SOURCE_UNAVAILABLE_ERRNOS:
            raise TelegramSourceUnavailable('Telegram archive source unavailable') from exc
        raise
    if result.get('reason'):
        from booksys_core.diagnostics import emit, diagnostic_fields
        emit(service='library', stage='local', code='failed' if result['status'] == 'rejected' else 'waiting',
             reason='invalid_archive' if result['status'] == 'rejected' else 'recovery_wait',
             refs=[{'kind': 'origin', 'id': oid}], **diagnostic_fields({'detail': str(result['reason'])}))
    if result.get('reason') == 'Stage enclosing deadline exceeded':
        raise RuntimeError(result['reason'])
    if telegram is not None and _temporary_reader_failure(result.get('reason', '')):
        raise LibraryError(result['reason'])
    refs = {'origins': [oid], 'assets': [result['sha256']] if result.get('sha256') else []}
    state = store.result_set('retire', refs, media=False)
    if state['origins'].get(oid) != origin:
        raise LibraryError('External origin changed during intake')
    origin = state['origins'][oid]
    origin.update(availability=result['status'], reason=result.get('reason', ''),
                  reader_policy=result.get('reader_policy'), validation_policy=READER_POLICY,
                  decoder_readiness=readiness, observed_at=now(), fingerprint=list(stamp))
    if result['status'] == 'validated':
        key = result['sha256']
        origin['sha256'] = key
        asset = state['assets'].setdefault(key, {**result, 'origins': [], 'assertions': [],
            'overrides': {}, 'disposition': 'pending', 'captured_hints': {}})
        refresh_intake_barcode(asset, result)
        if not asset['assertions']:
            for field, raw_field in [('genres', 'Genre'), ('public', 'AgeRating')]:
                raw = result.get('embedded', {}).get(raw_field)
                if raw:
                    asset['assertions'].append({'field': field, 'raw': raw,
                        'normalized': [x.strip() for x in raw.split(',')] if field == 'genres' else raw,
                        'source': 'embedded', 'upstream': 'embedded-unverified',
                        'url': 'sha256:' + key, 'retrieved_at': now(), 'validation': 'asserted'})
        if oid not in asset['origins']:
            asset['origins'].append(oid)
        from library.content_screen import apply

        apply(state, key)
    return _prepare_intake(store, state, at, successors)


def receive(store: Catalog, root: Path, captured: dict[str, Any], journal: dict[str, Any],
            queue: list[dict[str, Any]], *, stable_seconds: float = 2,
            incremental: bool = False, source_only: str | None = None,
            prepared: list[PreparedResult] | None = None, media_directory: Path | None=None,
            retirements: dict[str, Any] | None = None, replay_retired: bool = False,
            at: datetime | None = None, successors: list[Obligation] | None = None) -> dict[str, Any]:
    # The caller obtains immutable snapshots without holding a collector lock.
    # Parsing and hashing happen before the short catalogue compare-and-save.
    from retirement_history import intake_packages
    observed = {int(p['pid']): p for p in queue}
    submissions: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
    fallback_submissions: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    packages_by_source: dict[str, dict[int, dict[str, Any]]] = {}
    for source, submission in journal.get('submissions', {}).items():
        if source_only is not None and source != source_only:
            continue
        pid = submission.get('package_id')
        packages = intake_packages(observed, source, submission, (retirements or {}).get(source, {}))
        primary = packages.get(pid)
        submissions.append((source, submission, primary))
        for attempt in packages.values():
            if attempt['pid'] != pid:
                fallback_submissions.append((source, {'status': 'queued', 'package_id': attempt['pid'],
                                                      'name': attempt['name']}, attempt))
        packages_by_source[source] = packages
    submissions.extend(fallback_submissions)

    backend = store.backend()
    refs = {'origins': backend.ids('origins')} if backend is not None and source_only is None else {}
    if source_only is not None:
        from library.stage_inputs import origin_refs
        refs = origin_refs(store, source_only)
        for candidate_package in packages_by_source.get(source_only, {}).values():
            refs['origins'].extend(digest({'source': source_only, 'pid': candidate_package['pid'], 'fid': item['fid']})
                                   for item in candidate_package.get('links', []))
    state = store.result_set('retire', refs, media=False)
    assert isinstance(state, WorkingState)
    readiness = decoder_readiness()
    from library.bundle_worker import POLICY as BUNDLE_POLICY
    engine = {'bundle': BUNDLE_POLICY, 'reader': READER_POLICY, 'decoder_readiness': readiness}
    bundle_engine = digest(engine)
    generic_bundle_engine = digest({**engine, 'generic_archive': GENERIC_ARCHIVE_POLICY})
    def refresh_asset(key: str, oid: str, token: dict[str, Any]) -> None:
        refs = {kind: set(ids) for kind, ids in token['refs'].items()}
        refs.setdefault('assets', set()).add(key)
        origin_ids = refs.setdefault('origins', set())
        origin_ids.add(oid)
        fresh = store.result_set(token['action'], {kind: sorted(ids) for kind, ids in refs.items()},
                                 claims=token['claims'], media=False)
        assert isinstance(fresh, WorkingState) and fresh.conflict is not None
        # File validation used the old origin records. Reuse it only while they still match.
        old_origins = state.original['origins']
        if any(fresh['origins'].get(ident) != old_origins.get(ident)
               for ident in origin_ids | old_origins.keys()):
            raise ResultInputsChanged('Intake origin changed during asset load')
        for kind in TABLES:
            before, after = state.original[kind], state[kind]
            for ident in before.keys() | after.keys():
                if before.get(ident) == after.get(ident):
                    continue
                if fresh.original[kind].get(ident) != before.get(ident):
                    raise ResultInputsChanged('Intake update changed during asset load')
                if ident in after:
                    fresh[kind][ident] = after[ident]
                else:
                    del fresh[kind][ident]
        store.verify_result(fresh.conflict)
        state.update(fresh)
        state.original, state.conflict = fresh.original, fresh.conflict

    def load_asset(key: str, oid: str) -> None:
        if key in state['assets']:
            return
        assert state.conflict is not None
        try:
            try:
                expanded = store.extend_result(state.conflict, {'assets': [key]})
                existing = store.working_set('retire', {'assets': [key]}, media=False)
                # Bind the canonical read to the expanded snapshot, including absent keys.
                store.verify_result(expanded)
            except ResultInputsChanged:
                refresh_asset(key, oid, state.conflict)
                return
        except (LibraryError, OSError) as exc:
            from booksys_core.diagnostics import emit, exception_details
            emit(service='library', stage='local', code='failed', **exception_details(exc))
            # Same boundary as save(): a transient conflict retries the step, it never rejects the file.
            raise RuntimeError('Intake asset load failed') from exc
        state.conflict = expanded
        for kind in TABLES:
            for ident, record in existing[kind].items():
                if ident not in state[kind]:
                    state[kind][ident] = copy.deepcopy(record)
                    state.original[kind][ident] = record

    saved: set[str] = set()

    def save() -> None:
        try:
            if successors is None:
                store.save(state, expected=state['revision'])
            else:
                checkpoint = store.prepare(state)
                saved.update(_affected_assets(state, checkpoint.change))
                backend.commit(checkpoint.change, expected_revision=checkpoint.revision, conflict=checkpoint.conflict)
            fresh = store.result_set('retire', {'origins': list(state['origins'])}, media=False)
        except (LibraryError, OSError) as exc:
            from booksys_core.diagnostics import emit, exception_details
            emit(service='library', stage='local', code='failed', **exception_details(exc))
            raise RuntimeError('Intake save failed') from exc
        assert isinstance(fresh, WorkingState)
        state.clear()
        state.update(fresh)
        state.original, state.conflict = fresh.original, fresh.conflict
    if incremental:
        def priority(entry: tuple[str, dict[str, Any], dict[str, Any] | None]) -> tuple[bool, int]:
            source, submission, package = entry
            files = (package or {}).get('links', [])
            fresh = [item['fid'] for item in files if item.get('status') == 0 and
                     not state['origins'].get(digest({'source': source, 'pid': submission.get('package_id'),
                                                     'fid': item['fid']}), {}).get('sha256')]
            return bool(fresh), max(fresh, default=0)
        submissions.sort(key=priority, reverse=True)
    for source, submission, package in submissions:
        host = urlsplit(source).hostname or ''
        if (source not in captured.get('items', {}) or submission.get('status') != 'queued'
                or not (host == 'bookys-ebooks.com' or host.endswith('.bookys-ebooks.com'))):
            continue
        pid = submission['package_id']
        if package is None or package['name'] != submission['name']:
            for origin in state['origins'].values():
                if (origin['pid'] == pid and origin['source'] == source
                        and origin.get('availability') not in ('validated', 'bundle', 'multipart_member')):
                    origin['availability'] = 'package_missing'
            continue
        from library.multipart import receive_parts
        replay_bundle = replay_retired and package.get('retirement') == 'retired'
        receive_parts(state, media_directory or store.directory, root, source, package, captured['items'][source],
            stable_seconds, save=save, detached=media_directory is not None, load_asset=load_asset,
            replay_bundle=replay_bundle)
        for item in package.get('links', []):
            if is_multipart(item['name']):
                continue
            fid = item['fid']
            oid = digest({'source': source, 'pid': pid, 'fid': fid})
            name = item['name']
            if name == 'fiche.md' or name.startswith('couverture.'):
                continue
            origin = {'source': source, 'pid': pid, 'fid': fid,
                      'path': str(Path(item.get('input_folder', package['folder'])) / name),
                      'sha256': state['origins'].get(oid, {}).get('sha256'),
                      'observed_at': now(), 'availability': 'pending',
                      'transfer_status': item.get('status'),
                      'transfer_error': bool(item.get('error')),
                      'reported_size': item.get('size'), 'local_size': None, 'size_warning': ''}
            try:
                path = reception_path(root, item.get('input_folder', package['folder']), name)
                # Exact pinned pyLoad status: core/datatypes/pyfile.py: finished = 0.
                if type(item.get('status')) is not int or item['status'] != 0:
                    from library.presentation import terminal_transfer
                    terminal = terminal_transfer(item.get('status'))
                    origin['reason'] = terminal[1] if terminal else 'Transfer is not confirmed finished'
                elif not path.exists():
                    origin.update(availability='missing', reason='Finished origin is missing or renamed')
                else:
                    stamp = list(fingerprint(path))
                    # pyLoad arrived includes chunk overlaps removed during assembly.
                    # Only full reader validation establishes local file integrity.
                    size_fields = {'reported_size': item.get('size'), 'local_size': stamp[2],
                        'size_warning': 'Downloader-reported size differs from local file; reader validation required'
                                        if item.get('size') != stamp[2] else ''}
                    origin.update(size_fields)
                    previous = state['origins'].get(oid, {})
                    known = state['assets'].get(previous.get('sha256'), {})
                    if (incremental and 'fingerprint' not in previous
                            and previous.get('availability') == 'validated'
                            and previous.get('path') == origin['path']
                            and known.get('status') == 'validated' and known.get('size') == stamp[2]
                            and known.get('format') == path.suffix.lower().lstrip('.')
                            and sha256(path) == previous['sha256'] and list(fingerprint(path)) == stamp):
                        state['origins'][oid] = {**previous, **size_fields, 'fingerprint': stamp,
                            'availability': 'validated', 'reason': '',
                            'observed_at': origin['observed_at'], 'transfer_status': 0,
                            'transfer_error': bool(item.get('error'))}
                        continue
                    generic_archive = path.suffix.lower() in GENERIC_ARCHIVE_SUFFIXES
                    engine_policy = generic_bundle_engine if generic_archive else bundle_engine
                    previous_stamp = previous.get('fingerprint')
                    same_file = (previous_stamp == stamp or (previous.get('path') == origin['path']
                                 and same_file_identity(previous_stamp, stamp)))
                    same_attempt = (same_file and
                                    previous.get('bundle_engine_policy') == engine_policy)
                    nested = (previous.get('availability') == 'pending'
                              and 'Nested container' in previous.get('reason', ''))
                    use_bundle = (previous.get('bundle') or same_attempt
                                  or (not generic_archive and (previous.get('bundle_engine_policy') or nested)))
                    result: dict[str, Any] = {}
                    policy_retry = (previous.get('availability') in ('rejected', 'pending')
                                    and (previous.get('validation_policy', previous.get('reader_policy')) != READER_POLICY
                                         or previous.get('decoder_readiness', readiness) != readiness))
                    if not use_bundle:
                        due = retry_at(previous)
                        retry_due = due is not None and due <= time.time()
                        if (incremental and not retry_due and not policy_retry and same_file
                                and previous.get('path') == origin['path']
                                and previous.get('availability') in ('validated', 'rejected', 'pending')):
                            if previous.get('availability') == 'validated' and previous.get('sha256') not in state['assets']:
                                raise LibraryError('Cached origin references missing asset')
                            state['origins'][oid] = {**previous, **size_fields, 'observed_at': origin['observed_at'],
                                'transfer_status': 0, 'transfer_error': bool(item.get('error')), 'decoder_readiness': readiness}
                            continue
                        result = inspect_file(path, stable_seconds=stable_seconds, barcode=True, managed_intake=True)
                        if result.get('reason') == 'Stage enclosing deadline exceeded':
                            raise RuntimeError(result['reason'])
                        use_bundle = result['status'] == 'bundle' or (
                            result['status'] == 'pending' and 'Nested container' in result.get('reason', ''))
                    if use_bundle:
                        from library.bundles import receive_bundle
                        bundle_due = retry_at(previous, bundle=True)
                        retry_bundle = bundle_due is not None and bundle_due <= time.time()
                        if (incremental and not replay_bundle and not previous.get('bundle') and same_attempt and
                                previous.get('availability') in ('rejected', 'pending') and not retry_bundle):
                            state['origins'][oid] = {**previous, **size_fields, 'observed_at': origin['observed_at']}
                            continue
                        attempts = (int(previous.get('bundle_attempts', 0)) if previous.get('bundle') else
                                    int(previous.get('bundle_attempts', 0)) + 1 if same_attempt else 1)
                        origin.update(fingerprint=stamp, bundle_policy=BUNDLE_POLICY, bundle_engine_policy=engine_policy,
                                      bundle_attempts=attempts, bundle_next_attempt=previous.get('bundle_next_attempt', 0)
                                      if previous.get('bundle') else time.time() + (300 if attempts == 1 else 900))
                        receive_bundle(state, media_directory or store.directory, path, oid, origin,
                            captured['items'][source], save=save, load_asset=load_asset,
                            stable_seconds=stable_seconds, detached=media_directory is not None)
                        continue
                    if result['status'] == 'rejected':
                        from booksys_core.diagnostics import emit
                        emit(service='library', stage='local', code='failed', reason='invalid_archive')
                    count = (int(previous.get('intake_attempts', 0)) + 1
                             if same_file and not policy_retry else 1)
                    origin.update(intake_attempts=count, intake_next_attempt=time.time() + (300 if count == 1 else 900))
                    if list(fingerprint(path)) == stamp:
                        origin['fingerprint'] = stamp
                    origin.update(availability=result['status'], reason=result.get('reason', ''),
                                  reader_policy=result.get('reader_policy'), validation_policy=READER_POLICY,
                                  decoder_readiness=readiness)
                    if not origin['sha256']:
                        origin['sha256'] = result.get('sha256')
                    if result['status'] == 'validated':
                        key = result['sha256']
                        old_origin = previous
                        if old_origin and old_origin['sha256'] and old_origin['sha256'] != key:
                            raise LibraryError('Origin bytes changed after identification')
                        load_asset(key, oid)
                        asset = state['assets'].setdefault(key, {**result, 'origins': [], 'assertions': [],
                            'overrides': {}, 'disposition': 'pending', 'captured_hints': {}})
                        refresh_intake_barcode(asset, result)
                        if not asset['assertions']:
                            for field, raw_field in [('genres', 'Genre'), ('public', 'AgeRating')]:
                                raw = result.get('embedded', {}).get(raw_field)
                                if raw:
                                    asset['assertions'].append({'field': field, 'raw': raw,
                                        'normalized': [x.strip() for x in raw.split(',')] if field == 'genres' else raw,
                                        'source': 'embedded', 'upstream': 'embedded-unverified',
                                        'url': 'sha256:' + key, 'retrieved_at': now(), 'validation': 'asserted'})
                        if oid not in asset['origins']:
                            asset['origins'].append(oid)
                        asset['captured_hints'][source] = captured['items'][source]
            except (LibraryError, OSError) as exc:
                if str(exc) == 'Stage enclosing deadline exceeded':
                    raise RuntimeError(str(exc)) from exc
                from booksys_core.diagnostics import emit, exception_details
                emit(service='library', stage='local', code='failed',
                     **{**exception_details(exc), 'reason': 'invalid_archive'})
                origin.update(availability='rejected', reason=str(exc))
                previous_hash = state['origins'].get(oid, {}).get('sha256')
                if previous_hash:
                    origin['sha256'] = previous_hash
            canonical = state['origins'].get(oid, {})
            if canonical.get('bundle'):
                # This observation concerns the source archive. Children still link to the retained bundle.
                origin = {**canonical, **origin, 'path': canonical['path'], 'sha256': canonical['sha256']}
                if 'fingerprint' in canonical:
                    origin['fingerprint'] = canonical['fingerprint']
            state['origins'][oid] = origin
            if isinstance(asset_key := origin.get('sha256'), str) and asset_key in state['assets']:
                from library.content_screen import apply

                apply(state, asset_key)
            save()
    for origin in state['origins'].values():
        package = packages_by_source.get(origin['source'], {}).get(origin['pid'], {})
        if package.get('retirement') and package.get('retirement_source') == origin['source']:
            origin['retirement'] = package['retirement']
    if prepared is not None:
        prepared.append(_prepare_intake(store, state, at, successors, saved=saved))
        return state
    store.save(state, expected=state['revision'])
    if backend is None:
        return store.read()
    state['revision'] = store.revision
    result = WorkingState(state)
    result.media_omitted = True
    return result
