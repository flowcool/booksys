"""Publish a bounded list of committed CBZ copies to a reader-facing library."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from typing import Any, Literal, TypedDict, cast

import yaml

from library.admission import admission_path, eligible_asset, projection, slug, verify_admission
from library.catalog import Catalog
from library.locking import check_effect
from library.operational_state import CopyOperations
from library.primitives import LibraryError, atomic_yaml, digest, lock, sync_dir
from library.readers import fingerprint, sha256
from library.reading_edits import RemovedPage, compare_duplicates, snapshot
from library.work_identity import normalized


FAMILIES = {'BD': 'bd', 'Manga': 'manga', 'Comics': 'comics'}
HASH = re.compile('[0-9a-f]{64}')
MAX_PILOT = 50
REMOVAL_AUDIT_PAGE = 32


class Entry(TypedDict):
    asset: str
    sha256: str
    target: str


class Record(Entry):
    previous: str
    pending: bool


class Absence(Entry):
    confirmed: bool



class Edit(Entry):
    operation: str
    previous_sha256: str
    corrected_sha256: str
    removed_pages: list[RemovedPage]


def target_path(relative: str) -> Path:
    path = Path(relative)
    if (path.is_absolute() or len(path.parts) != 3 or '..' in path.parts
            or path.parts[0] not in FAMILIES.values() or path.suffix != '.cbz'
            or str(path) != relative):
        raise LibraryError('Invalid reading target path')
    return path


def allowlist(path: Path) -> list[Entry]:
    try:
        with path.open('rb') as stream:
            raw = stream.read(65537)
        data = json.loads(raw) if len(raw) <= 65536 else None
    except (ValueError, RecursionError) as exc:
        raise LibraryError('Invalid reading allowlist JSON') from exc
    if (not isinstance(data, dict) or set(data) != {'schema', 'entries'}
            or type(data['schema']) is not int or data['schema'] != 1
            or not isinstance(data['entries'], list) or len(data['entries']) > MAX_PILOT):
        raise LibraryError('Invalid reading allowlist')
    entries = data['entries']
    integral_series: set[tuple[str, str]] = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {'asset', 'sha256', 'target'}
                or not all(isinstance(value, str) for value in entry.values())
                or not HASH.fullmatch(entry['asset']) or not HASH.fullmatch(entry['sha256'])):
            raise LibraryError('Invalid reading allowlist entry')
        path = target_path(entry['target'])
        if re.match(r'^Intégrale(?: |$)', path.stem):
            series = (path.parts[0], normalized(path.parts[1], 'series'))
            if series in integral_series:
                raise LibraryError('Reading allowlist contains multiple integrals for a series')
            integral_series.add(series)
    if len({entry['asset'] for entry in entries}) != len(entries) or len({
            entry['target'].casefold() for entry in entries}) != len(entries):
        raise LibraryError('Reading allowlist repeats an asset or target')
    return entries


@dataclass(frozen=True)
class Candidate:
    asset: str
    sha256: str
    source: Path
    family: str
    series: str
    issue: str
    title: str
    integral: bool = False
    operation: str = ''

    @property
    def series_key(self) -> str:
        return digest([self.family, normalized(self.series, 'series')])

    @property
    def issue_key(self) -> str:
        return self.series_key + ':' + digest(['integral'] if self.integral else self.issue)


def integral_ordinal(origins: dict[str, dict[str, Any]], asset_id: str) -> str:
    from library.names import parse_name

    markers: set[str] = set()
    numbered = False
    for origin in origins.values():
        path = origin.get('path')
        if (origin.get('availability') != 'validated' or origin.get('sha256') != asset_id
                or origin.get('parent_origin') or not isinstance(path, str)):
            continue
        label = Path(path).stem
        markers.update(re.findall(r'(?<!\S)#INT([0-9]{0,3})(?=\s|$)', label, re.I))
        numbered |= bool(parse_name(Path(path).name).get('number')
                         or re.search(r'(?<!\S)#\s*[0-9]+(?=\s|$)', label))
    ordinals = {str(int(value)) for value in markers if value}
    if not markers or numbered or len(ordinals) > 1:
        raise LibraryError('Reading publication requires a confirmed integral marker without a numbered contradiction')
    return next(iter(ordinals), '')


def candidate(catalog: Catalog, library: Path, asset_id: str, *, operation: str = '',
              require_selection: bool = False, allow_integrals: bool = False) -> Candidate:
    store = catalog.backend()
    asset = store.get('assets', asset_id, media=False)
    if asset is None or not eligible_asset(asset):
        raise LibraryError('Asset is not eligible for reading publication')
    work = asset.get('work_result', {})
    admission = asset.get('admission', {})
    if operation and admission.get('operation') != operation:
        raise LibraryError('Reading admission changed after discovery')
    if require_selection and (asset.get('reader_selection') or {}).get('review'):
        raise LibraryError('Reading issue has an unresolved alternate copy')
    if (work.get('status') not in ('identified', 'series_identified')
            or admission.get('status') != 'classified'
            or (asset.get('reader_selection') or {}).get('duplicate_of')
            or set(work.get('field_conflicts', {})) & {'family', 'series', 'number', 'integral'}):
        raise LibraryError('Reading publication requires a classified issue without a conflict')
    fields = work['work']
    if work['status'] == 'identified':
        fields = {**fields, **asset.get('overrides', {})}
    family, series, number = (fields.get(field) for field in ('family', 'series', 'number'))
    integral = fields.get('integral')
    if (not isinstance(family, str) or family not in FAMILIES
            or not isinstance(series, str) or not normalized(series, 'series')
            or (integral and (not allow_integrals or integral is not True))
            or (not integral and (isinstance(number, bool) or not isinstance(number, (str, int, float))))):
        raise LibraryError('Reading publication requires a confirmed family, series and issue')
    if integral:
        if work['status'] != 'identified' or (asset.get('reader_selection') or {}).get('review'):
            raise LibraryError('Reading publication requires an identified integral without an alternate copy')
        issue = integral_ordinal(store.get_many('origins', asset['origins'], media=False), asset_id)
    else:
        if not re.fullmatch(r'[0-9]{1,6}(?:[.,][0-9]{1,4}|[a-zA-Z])?', str(number).strip()):
            raise LibraryError('Reading issue number is missing or ambiguous')
        issue = normalized(number, 'number')
        if not issue:
            raise LibraryError('Reading issue number is missing or ambiguous')
    if projection({'assets': {asset_id: asset}}, asset_id)['signature'] != admission.get('signature'):
        raise LibraryError('Current metadata does not match the committed admission')
    verify_admission(CopyOperations(store._database, 'admission'), asset_id, admission)
    source = admission_path(library, admission['target']) / 'book.cbz'
    artifact = admission['manifest'].get('book.cbz', '')
    if not HASH.fullmatch(artifact) or source.is_symlink() or not source.is_file():
        raise LibraryError('Committed reading CBZ is missing or invalid')
    title = fields.get('title') if work['status'] == 'identified' else ''
    title = title if isinstance(title, str) and normalized(title, 'title') != normalized(series, 'series') else ''
    return Candidate(asset_id, artifact, source, family, series, issue, title, bool(integral), admission['operation'])


def require_reading_mount(root: Path, expected_source: str) -> None:
    mounts: list[tuple[Path, str, str, str]] = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        row = line.split()
        name = Path(re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), row[4]))
        if name == root or name.is_relative_to(root):
            separator = row.index('-')
            mounts.append((name, row[separator + 1], row[separator + 2], row[5]))
    if (len(mounts) != 1 or mounts[0][:3] != (root, 'nfs', expected_source)
            or 'rw' not in mounts[0][3].split(',')):
        raise LibraryError('Reading root is not the expected writable NFS mount')


class ReadingPublisher:
    def __init__(self, root: Path, state: Path, *, check_mount: Callable[[], None],
                 owner: int | None = None):
        self.root, self.state, self.check_mount = root, state, check_mount
        self.owner = os.getuid() if owner is None else owner
        self.private = root / '.booksys'
        self.journal = self.private / 'reading.yaml'
        self.absences_path = self.private / 'reading-absences.yaml'
        self.edits_path = self.private / 'reading-edits.yaml'
        self.edited_files = self.private / 'edited'

    def directory(self, path: Path, *, create: bool = False, mode: int = 0o755) -> None:
        if create and not path.exists():
            check_effect()
            try:
                path.mkdir(mode=mode)
                sync_dir(path.parent)
            except FileExistsError:
                pass
        status = path.lstat()
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != self.owner or status.st_mode & 0o022:
            raise LibraryError('Reading directory requires exclusive ownership')

    def guard(self) -> None:
        if not self.root.is_absolute() or self.root.resolve() != self.root:
            raise LibraryError('Reading root must be absolute without symlinks')
        self.check_mount()
        self.directory(self.root)

    def journal_values(self, path: Path, label: str) -> dict[str, Any]:
        if not self.private.exists() and not self.private.is_symlink():
            return {}
        self.directory(self.private)
        if not path.exists() and not path.is_symlink():
            return {}
        self.check_file(path)
        with path.open('rb') as stream:
            raw = stream.read(4 * 1024**2 + 1)
        try:
            value = yaml.safe_load(raw) if len(raw) <= 4 * 1024**2 else None
        except (yaml.YAMLError, RecursionError) as exc:
            raise LibraryError(f'Invalid reading {label} journal') from exc
        if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('issues'), dict):
            raise LibraryError(f'Invalid reading {label} journal')
        return cast(dict[str, Any], value['issues'])

    def records(self) -> dict[str, Record]:
        records = self.journal_values(self.journal, 'publication')
        for key, record in records.items():
            if (not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}:[0-9a-f]{64}', key)
                    or not isinstance(record, dict)
                    or set(record) != {'asset', 'sha256', 'target', 'previous', 'pending'}
                    or not isinstance(record['pending'], bool)
                    or not all(isinstance(record[field], str) for field in ('asset', 'sha256', 'target', 'previous'))
                    or not HASH.fullmatch(record['asset']) or not HASH.fullmatch(record['sha256'])
                    or record['previous'] and not HASH.fullmatch(record['previous'])):
                raise LibraryError('Invalid reading publication journal record')
            target_path(record['target'])
        return cast(dict[str, Record], records)

    def absences(self, records: dict[str, Record]) -> dict[str, Absence]:
        absences = self.journal_values(self.absences_path, 'absence')
        for issue, absence in absences.items():
            previous = records.get(issue)
            if (previous is None or previous['pending'] or not isinstance(absence, dict)
                    or set(absence) != {'asset', 'sha256', 'target', 'confirmed'}
                    or type(absence['confirmed']) is not bool
                    or (absence['asset'], absence['sha256'], absence['target'])
                    != (previous['asset'], previous['sha256'], previous['target'])):
                raise LibraryError('Reading absence differs from the publication journal')
        return cast(dict[str, Absence], absences)

    def edits(self, records: dict[str, Record]) -> dict[str, Edit]:
        edits = self.journal_values(self.edits_path, 'edit')
        for issue, edit in edits.items():
            previous = records.get(issue)
            if (previous is None or previous['pending'] or not isinstance(edit, dict)
                    or set(edit) != {'asset', 'sha256', 'target', 'operation', 'previous_sha256',
                                     'corrected_sha256', 'removed_pages'}
                    or (edit['asset'], edit['sha256'], edit['target'])
                    != (previous['asset'], previous['sha256'], previous['target'])
                    or not isinstance(edit['operation'], str) or not re.fullmatch('[0-9a-f]{32}', edit['operation'])
                    or any(not isinstance(edit[key], str) or not HASH.fullmatch(edit[key])
                           for key in ('previous_sha256', 'corrected_sha256'))
                    or not isinstance(edit['removed_pages'], list) or not edit['removed_pages']
                    or any(not isinstance(page, dict) or set(page) != {'name', 'sha256'}
                           or not isinstance(page['name'], str) or not isinstance(page['sha256'], str)
                           or not HASH.fullmatch(page['sha256']) for page in edit['removed_pages'])):
                raise LibraryError('Reading edit differs from the publication journal')
        return cast(dict[str, Edit], edits)

    def save_absences(self, absences: dict[str, Absence]) -> None:
        self.guard()
        self.directory(self.private)
        check_effect()
        atomic_yaml(self.absences_path, {'schema': 1, 'issues': absences})

    @staticmethod
    def report_absence(absence: Absence) -> None:
        from booksys_core.diagnostics import emit
        emit(service='library', stage='local', queue='reading', code='waiting',
             reason='recovery_wait', detail='Published reading copy is absent',
             refs=[{'kind': 'asset', 'id': absence['asset']}])

    def target_missing(self, target: Path) -> bool:
        for directory in (target.parent.parent, target.parent):
            try:
                self.directory(directory)
            except FileNotFoundError:
                return True
        try:
            target.lstat()
        except FileNotFoundError:
            return True
        return False

    def observe_removals(self, after: str) -> str:
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.guard()
            records = self.records()
            absences = self.absences(records)
            keys = sorted(records)
            page = keys[bisect_right(keys, after):][:REMOVAL_AUDIT_PAGE]
            found: list[str] = []
            for issue in page:
                previous = records[issue]
                if not previous['pending'] and issue not in absences:
                    if self.target_missing(self.root / target_path(previous['target'])):
                        found.append(issue)
            if found:
                self.guard()
            added: list[Absence] = []
            for issue in found:
                previous = records[issue]
                if self.target_missing(self.root / target_path(previous['target'])):
                    absences[issue] = {'asset': previous['asset'], 'sha256': previous['sha256'],
                                       'target': previous['target'], 'confirmed': False}
                    added.append(absences[issue])
            if added:
                self.save_absences(absences)
                for absence in added:
                    self.report_absence(absence)
            return page[-1] if len(page) == REMOVAL_AUDIT_PAGE else ''

    def poll_removals(self, after: str) -> str:
        from booksys_core.diagnostics import emit, exception_details

        try:
            return self.observe_removals(after)
        except (LibraryError, OSError) as exc:
            emit(service='library', stage='local', queue='reading', code='degraded', **exception_details(exc))
            return after

    def confirm_removal(self, asset: str, expected_sha256: str, relative: str) -> None:
        target = self.root / target_path(relative)
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.guard()
            records = self.records()
            absences = self.absences(records)
            edits = self.edits(records)
            issue = next((key for key, previous in records.items()
                          if previous['asset'] == asset and previous['target'] == relative
                          and (edits[key]['corrected_sha256'] if key in edits else previous['sha256']) == expected_sha256
                          and not previous['pending']), None)
            if issue is None or not self.target_missing(target):
                raise LibraryError('Removal requires the exact absent finalized reading copy')
            self.guard()
            if not self.target_missing(target):
                raise LibraryError('Reading copy returned before removal confirmation')
            if issue in absences and absences[issue]['confirmed']:
                return
            absences[issue] = {'asset': asset, 'sha256': records[issue]['sha256'], 'target': relative, 'confirmed': True}
            self.save_absences(absences)

    def import_edit(self, book: Candidate, expected_sha256: str, corrected_sha256: str,
                    relative: str) -> list[str]:
        if (not HASH.fullmatch(expected_sha256) or not HASH.fullmatch(corrected_sha256)
                or expected_sha256 == corrected_sha256 or not re.fullmatch('[0-9a-f]{32}', book.operation)):
            raise LibraryError('Reading edit requires an exact admission and distinct CBZ hashes')
        target = self.root / target_path(relative)
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.guard()
            records = self.records()
            previous = records.get(book.issue_key)
            edits = self.edits(records)
            active = edits.get(book.issue_key)
            absence = self.absences(records).get(book.issue_key)
            if (previous is None or previous['pending'] or (absence and absence['confirmed'])
                    or (previous['asset'], previous['sha256'], previous['target']) != (book.asset, book.sha256, relative)):
                raise LibraryError('Reading edit requires the exact finalized Booksys publication')
            self.directory(target.parent.parent)
            self.directory(target.parent)
            self.check_file(target)
            if (active and active['previous_sha256'] == expected_sha256
                    and active['corrected_sha256'] == corrected_sha256):
                self.directory(self.edited_files)
                retained = self.edited_files / (corrected_sha256 + '.cbz')
                self.check_file(retained)
                if sha256(target) != corrected_sha256 or sha256(retained) != corrected_sha256:
                    raise LibraryError('Previously imported reading edit no longer matches')
                return [page['name'] for page in active['removed_pages']]
            before = self.edited_files / (expected_sha256 + '.cbz') if active else book.source
            if (active['corrected_sha256'] if active else previous['sha256']) != expected_sha256:
                raise LibraryError('Reading edit does not match the retained edition digest')
            if active:
                self.directory(self.edited_files)
                self.check_file(before)
            with TemporaryDirectory(dir=self.private) as staging:
                incoming = Path(staging) / 'book.cbz'
                observed = snapshot(target, incoming, corrected_sha256)
                removed = compare_duplicates(before, expected_sha256, incoming, corrected_sha256)
                self.guard()
                self.directory(target.parent.parent)
                self.directory(target.parent)
                self.check_file(target)
                if fingerprint(target) != observed or sha256(target) != corrected_sha256:
                    raise LibraryError('External reading edit changed after verification')
                self.directory(self.edited_files, create=True, mode=0o700)
                retained = self.edited_files / (corrected_sha256 + '.cbz')
                try:
                    os.link(incoming, retained)
                except FileExistsError:
                    self.check_file(retained)
                    if sha256(retained) != corrected_sha256:
                        raise LibraryError('Retained reading edit has unexpected bytes') from None
                sync_dir(self.edited_files)
                self.guard()
                self.directory(target.parent.parent)
                self.directory(target.parent)
                self.check_file(target)
                if fingerprint(target) != observed:
                    raise LibraryError('External reading edit changed before recording')
                edits[book.issue_key] = {'asset': book.asset, 'sha256': book.sha256, 'target': relative,
                                         'operation': book.operation, 'previous_sha256': expected_sha256,
                                         'corrected_sha256': corrected_sha256, 'removed_pages': removed}
                atomic_yaml(self.edits_path, {'schema': 1, 'issues': edits})
                return [page['name'] for page in removed]

    def check_file(self, path: Path) -> None:
        status = path.lstat()
        if not stat.S_ISREG(status.st_mode) or status.st_uid != self.owner or status.st_mode & 0o022:
            raise LibraryError('Unmanaged reading file')

    @staticmethod
    def choose_target(book: Candidate, records: dict[str, Record]) -> str:
        previous = records.get(book.issue_key)
        if previous is not None:
            if previous['asset'] != book.asset:
                raise LibraryError('Reading issue already has a different selected copy')
            return previous['target']
        if any(record['asset'] == book.asset for record in records.values()):
            raise LibraryError('Reading family, series or issue changed and requires review')
        family = FAMILIES[book.family]
        folder = next((target_path(record['target']).parent for key, record in records.items()
                       if key.startswith(book.series_key + ':')), Path(family) / slug(book.series))
        if any(target_path(record['target']).parent.as_posix().casefold() == folder.as_posix().casefold()
               for key, record in records.items() if not key.startswith(book.series_key + ':')):
            raise LibraryError('Reading series folder conflicts with a different series')
        number = slug(book.issue).zfill(2) if book.issue or not book.integral else ''
        label = f'Intégrale {number}'.rstrip() if book.integral else f'T{number}'
        title = (' - ' + slug(book.title)) if book.title else ''
        stem = (label + title).encode()[:220].decode(errors='ignore').rstrip(' .-')
        return (folder / (stem + '.cbz')).as_posix()

    def target(self, book: Candidate) -> str:
        self.guard()
        return self.choose_target(book, self.records())

    def save(self, records: dict[str, Record]) -> None:
        self.guard()
        self.directory(self.private)
        check_effect()
        atomic_yaml(self.journal, {'schema': 1, 'issues': records})

    def publish(self, book: Candidate, expected_target: str | None, *,
                allow_superseded: bool = False) -> Literal['verified', 'missing', 'removed', 'edited', 'conflict']:
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.guard()
            records = self.records()
            absences = self.absences(records)
            edit = self.edits(records).get(book.issue_key)
            absence = absences.get(book.issue_key)
            if absence and absence['confirmed']:
                if expected_target is not None and expected_target != absence['target']:
                    raise LibraryError('Reading target differs from the approved path')
                return 'removed'
            relative = self.choose_target(book, records)
            if expected_target is not None and relative != expected_target:
                raise LibraryError('Reading target differs from the approved path')
            target = self.root / target_path(relative)
            previous = records.get(book.issue_key)
            if any(record['pending'] for key, record in records.items() if key != book.issue_key):
                raise LibraryError('A prior reading publication requires reconciliation')
            for parent in (target.parent.parent, target.parent):
                if parent.exists() or parent.is_symlink():
                    self.directory(parent)
            exists = target.exists() or target.is_symlink()
            if exists:
                if previous is None:
                    raise LibraryError('Unmanaged reading target already exists')
                self.check_file(target)
            current = sha256(target) if exists else ''
            if previous and not previous['pending']:
                if not exists:
                    self.guard()
                    if not self.target_missing(target):
                        return 'conflict'
                    absences[book.issue_key] = {'asset': previous['asset'], 'sha256': previous['sha256'],
                                               'target': relative, 'confirmed': False}
                    if absence is None:
                        self.save_absences(absences)
                        self.report_absence(absences[book.issue_key])
                    return 'missing'
                expected = edit['corrected_sha256'] if edit else previous['sha256']
                if current != expected:
                    return 'conflict'
                if absence:
                    del absences[book.issue_key]
                    self.save_absences(absences)
                if edit:
                    return 'edited'
            old = current
            if previous and previous['pending']:
                if previous['sha256'] != book.sha256:
                    if not allow_superseded:
                        raise LibraryError('Prior reading publication does not match the approved CBZ')
                    if current not in (previous['previous'], previous['sha256']):
                        raise LibraryError('Unexpected reading file during reconciliation')
                    self.clear_temporary(replace(book, sha256=previous['sha256']))
                elif current == book.sha256:
                    previous['pending'] = False
                    previous['previous'] = ''
                    self.save(records)
                    self.clear_temporary(book)
                    return 'verified'
                elif current != previous['previous']:
                    raise LibraryError('Unexpected reading file during reconciliation')
            elif previous and current == book.sha256:
                self.clear_temporary(book)
                return 'verified'

            self.directory(self.private, create=True, mode=0o700)
            temporary = self.temporary(book)
            self.clear_temporary(book)
            check_effect()
            mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with book.source.open('rb') as source, os.fdopen(os.open(temporary, mode, 0o644), 'wb') as copied:
                shutil.copyfileobj(source, copied)
                copied.flush()
                os.fsync(copied.fileno())
            if sha256(temporary) != book.sha256:
                self.clear_temporary(book)
                raise LibraryError('Committed admission CBZ digest changed')
            self.guard()
            self.directory(target.parent.parent, create=not old)
            self.directory(target.parent, create=not old)
            records[book.issue_key] = {'asset': book.asset, 'sha256': book.sha256,
                                      'target': relative, 'previous': old, 'pending': True}
            self.save(records)
            self.guard()
            self.directory(target.parent.parent)
            self.directory(target.parent)
            if old:
                self.check_file(target)
                if sha256(target) != old:
                    raise LibraryError('Reading target changed before replacement')
                check_effect()
                os.replace(temporary, target)
            else:
                check_effect()
                try:
                    os.link(temporary, target)
                except FileExistsError as exc:
                    raise LibraryError('Unmanaged reading target already exists') from exc
            sync_dir(target.parent)
            if sha256(target) != book.sha256:
                raise LibraryError('Final reading CBZ digest differs from the journal')
            records[book.issue_key]['pending'] = False
            records[book.issue_key]['previous'] = ''
            self.save(records)
            self.clear_temporary(book)
            return 'verified'

    def temporary(self, book: Candidate) -> Path:
        return self.private / f'{book.asset}-{book.sha256}.part'

    def clear_temporary(self, book: Candidate) -> None:
        temporary = self.temporary(book)
        if temporary.exists() or temporary.is_symlink():
            self.guard()
            self.directory(self.private)
            self.check_file(temporary)
            check_effect()
            temporary.unlink()
            sync_dir(self.private)


def configured(state: Path) -> ReadingPublisher | None:
    setting = os.environ.get('BOOKSYS_READING_ROOT')
    if not setting:
        return None
    source = os.environ.get('BOOKSYS_READING_NFS_SOURCE')
    uid = os.environ.get('BOOKSYS_NAS_WRITER_UID', '')
    if not source or not uid.isdecimal():
        raise LibraryError('Reading publication requires a pinned NFS source and writer UID')
    root = Path(setting)
    return ReadingPublisher(root, state, check_mount=lambda: require_reading_mount(root, source),
                            owner=int(uid))


class ReadingPilot:
    """One bounded operation per worker turn, independently of admission."""
    def __init__(self, catalog: Catalog, library: Path):
        self.catalog, self.library = catalog, library
        self.done: set[tuple[str, str, str]] = set()
        self.after: tuple[str, str, str] | None = None
        self.removal_after = ''

    def step(self) -> str | None:
        publisher = configured(self.catalog.directory)
        if publisher is None:
            return None
        setting = os.environ.get('BOOKSYS_READING_ALLOWLIST')
        if not setting:
            raise LibraryError('Reading publication requires an exact allowlist')
        entries = [(entry['asset'], entry['sha256'], entry['target'])
                   for entry in allowlist(Path(setting))]
        self.done.intersection_update(entries)
        if self.after is not None and self.after in entries:
            start = entries.index(self.after) + 1
            entries = entries[start:] + entries[:start]
        remaining = [entry for entry in entries if entry not in self.done]
        self.removal_after = publisher.poll_removals(self.removal_after)
        if not remaining:
            return None
        publisher.guard()
        pending = [record for record in publisher.records().values() if record['pending']]
        stamp = remaining[0]
        if pending:
            if len(pending) != 1:
                raise LibraryError('Multiple reading publications require reconciliation')
            record = pending[0]
            stamp = record['asset'], record['sha256'], record['target']
            if stamp not in remaining:
                raise LibraryError('Unfinished reading publication is outside the approved list')
        asset_id, expected_hash, target = stamp
        book = candidate(self.catalog, self.library, asset_id, allow_integrals=True)
        if book.sha256 != expected_hash:
            raise LibraryError('Reading source differs from the approved CBZ hash')
        status = publisher.publish(book, target)
        self.after = stamp
        if status not in ('missing', 'conflict'):
            self.done.add(stamp)
        return book.asset if status == 'verified' else None


def main() -> None:
    parser = argparse.ArgumentParser(description='Plan reading publication without writing files')
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--include-integrals', action='store_true', help='Preview integral candidates for an exact list')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--confirm-removal', nargs=3, metavar=('ASSET', 'SHA256', 'TARGET'),
                        help='Confirm the exact absent finalized reading copy without deleting any file')
    action.add_argument('--import-edit', nargs=4, metavar=('ASSET', 'PREVIOUS_SHA256', 'CORRECTED_SHA256', 'TARGET'),
                        help='Verify and retain an exact duplicate-only edit without replacing its public copy')
    parser.add_argument('asset', nargs='*')
    args = parser.parse_args()
    publisher = configured(args.state)
    if args.confirm_removal:
        if publisher is None or args.asset or args.include_integrals:
            parser.error('A removal confirmation needs a configured reading root and no preview assets')
        publisher.confirm_removal(*args.confirm_removal)
        print(json.dumps({'status': 'removed', 'target': args.confirm_removal[2]}, ensure_ascii=False))
        return
    if args.import_edit:
        if publisher is None or args.asset or args.include_integrals:
            parser.error('A reading edit needs a configured reading root and no preview assets')
        asset, expected, corrected, target = args.import_edit
        if not all(HASH.fullmatch(value) for value in (asset, expected, corrected)) or expected == corrected:
            parser.error('A reading edit requires an asset hash and two distinct full CBZ hashes')
        target_path(target)
        book = candidate(Catalog(args.state), args.library, asset, allow_integrals=True)
        removed = publisher.import_edit(book, expected, corrected, target)
        print(json.dumps({'status': 'edited', 'target': target, 'removed_pages': removed}, ensure_ascii=False))
        return
    if not args.asset:
        parser.error('Provide at least one asset to preview')
    catalog = Catalog(args.state)
    for asset_id in args.asset:
        try:
            if not HASH.fullmatch(asset_id):
                raise LibraryError('Invalid asset SHA-256')
            book = candidate(catalog, args.library, asset_id, allow_integrals=args.include_integrals)
            relative = publisher.target(book) if publisher else ReadingPublisher.choose_target(book, {})
            result: dict[str, Any] = {'asset': asset_id, 'sha256': book.sha256,
                'source': str(book.source), 'target': relative,
                'family': book.family, 'series': book.series, 'issue': book.issue, 'disposition': 'candidate'}
            if book.integral:
                result['integral'] = True
        except (LibraryError, OSError) as exc:
            result = {'asset': asset_id, 'disposition': 'withheld', 'reason': str(exc)}
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
