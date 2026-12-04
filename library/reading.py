"""Publish a bounded list of committed CBZ copies to a reader-facing library."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Literal, TypedDict, cast

import yaml

from booksys_core.diagnostics import emit
from library.admission import admission_path, eligible_asset, projection, slug, verify_admission
from library.catalog import Catalog
from library.locking import check_effect
from library.operational_state import CopyOperations
from library.primitives import LibraryError, atomic_yaml, digest, lock, sync_dir
from library.readers import sha256
from library.work_identity import normalized


FAMILIES = {'BD': 'bd', 'Manga': 'manga', 'Comics': 'comics'}
HASH = re.compile('[0-9a-f]{64}')
MAX_PILOT = 50


class Entry(TypedDict):
    asset: str
    sha256: str
    target: str


class Record(Entry):
    previous: str
    pending: bool


PublicationStatus = Literal['published', 'already_published', 'uncertain']
PUBLICATION_DETAILS: dict[PublicationStatus, str] = {
    'published': 'Reading CBZ published',
    'already_published': 'Reading copy already published',
    'uncertain': 'Initial reading publication remains unconfirmed',
}


def reservation(records: dict[str, Record], asset: str, issue_key: str = '') -> Record | None:
    return next((record for record in records.values() if record['asset'] == asset), records.get(issue_key))


def reservation_status(record: Record) -> Literal['already_published', 'uncertain']:
    # In v1 a pending replacement proves a prior publication. A pending initial
    # link could have succeeded before interruption, even if its file vanished.
    return 'uncertain' if record['pending'] and not record['previous'] else 'already_published'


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

    @property
    def series_key(self) -> str:
        return series_key(self.family, self.series)

    @property
    def issue_key(self) -> str:
        return issue_key(self.family, self.series, self.issue, self.integral)


def series_key(family: str, series: str) -> str:
    return digest([family, normalized(series, 'series')])


def issue_key(family: str, series: str, issue: str, integral: bool) -> str:
    return series_key(family, series) + ':' + digest(['integral'] if integral else issue)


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
    selected = select_candidate(catalog, library, asset_id, {}, operation=operation,
                                require_selection=require_selection, allow_integrals=allow_integrals)
    assert isinstance(selected, Candidate)
    return selected


def select_candidate(catalog: Catalog, library: Path, asset_id: str, records: dict[str, Record], *,
                     operation: str = '', require_selection: bool = False,
                     allow_integrals: bool = False) -> Candidate | Record:
    prior = reservation(records, asset_id)
    if prior is not None:
        return prior
    store = catalog.backend()
    asset = store.get('assets', asset_id, media=False)
    if asset is None:
        raise LibraryError('Asset is not eligible for reading publication')
    work = asset.get('work_result', {})
    if (work.get('status') not in ('identified', 'series_identified')
            or set(work.get('field_conflicts', {})) & {'family', 'series', 'number', 'integral'}):
        raise LibraryError('Reading publication requires an identified issue without a conflict')
    fields = work['work']
    if work['status'] == 'identified':
        fields = {**fields, **asset.get('overrides', {})}
    family, series, number = (fields.get(field) for field in ('family', 'series', 'number'))
    integral = fields.get('integral')
    if (not isinstance(family, str) or family not in FAMILIES
            or not isinstance(series, str) or not normalized(series, 'series')
            or (integral and integral is not True)
            or (not integral and (isinstance(number, bool) or not isinstance(number, (str, int, float))))):
        raise LibraryError('Reading publication requires a confirmed family, series and issue')
    issue = ''
    if not integral:
        if not re.fullmatch(r'[0-9]{1,6}(?:[.,][0-9]{1,4}|[a-zA-Z])?', str(number).strip()):
            raise LibraryError('Reading issue number is missing or ambiguous')
        issue = normalized(number, 'number')
        if not issue:
            raise LibraryError('Reading issue number is missing or ambiguous')
    prior = records.get(issue_key(family, series, issue, bool(integral)))
    if prior is not None:
        return prior

    if not eligible_asset(asset):
        raise LibraryError('Asset is not eligible for reading publication')
    admission = asset.get('admission', {})
    selection = asset.get('reader_selection') or {}
    if operation and admission.get('operation') != operation:
        raise LibraryError('Reading admission changed after discovery')
    if require_selection and selection.get('review'):
        raise LibraryError('Reading issue has an unresolved alternate copy')
    if admission.get('status') != 'classified' or selection.get('duplicate_of'):
        raise LibraryError('Reading publication requires a classified issue without a conflict')
    if integral:
        if not allow_integrals:
            raise LibraryError('Reading publication requires a confirmed family, series and issue')
        if work['status'] != 'identified' or selection.get('review'):
            raise LibraryError('Reading publication requires an identified integral without an alternate copy')
        issue = integral_ordinal(store.get_many('origins', asset['origins'], media=False), asset_id)
    if projection({'assets': {asset_id: asset}}, asset_id)['signature'] != admission.get('signature'):
        raise LibraryError('Current metadata does not match the committed admission')
    verify_admission(CopyOperations(store._database, 'admission'), asset_id, admission)
    source = admission_path(library, admission['target']) / 'book.cbz'
    artifact = admission['manifest'].get('book.cbz', '')
    if not HASH.fullmatch(artifact) or source.is_symlink() or not source.is_file():
        raise LibraryError('Committed reading CBZ is missing or invalid')
    title = fields.get('title') if work['status'] == 'identified' else ''
    title = title if isinstance(title, str) and normalized(title, 'title') != normalized(series, 'series') else ''
    return Candidate(asset_id, artifact, source, family, series, issue, title, bool(integral))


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

    def records(self) -> dict[str, Record]:
        if not self.private.exists() and not self.private.is_symlink():
            return {}
        self.directory(self.private)
        if not self.journal.exists() and not self.journal.is_symlink():
            return {}
        self.check_file(self.journal)
        with self.journal.open('rb') as stream:
            raw = stream.read(4 * 1024**2 + 1)
        try:
            value = yaml.safe_load(raw) if len(raw) <= 4 * 1024**2 else None
        except (yaml.YAMLError, RecursionError) as exc:
            raise LibraryError('Invalid reading publication journal') from exc
        if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('issues'), dict):
            raise LibraryError('Invalid reading publication journal')
        records = value['issues']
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

    def check_file(self, path: Path) -> None:
        status = path.lstat()
        if not stat.S_ISREG(status.st_mode) or status.st_uid != self.owner or status.st_mode & 0o022:
            raise LibraryError('Unmanaged reading file')

    @staticmethod
    def choose_target(book: Candidate, records: dict[str, Record]) -> str:
        prior = reservation(records, book.asset, book.issue_key)
        if prior is not None:
            return prior['target']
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
        relative = (folder / (stem + '.cbz')).as_posix()
        if any(record['target'].casefold() == relative.casefold() for record in records.values()):
            raise LibraryError('Reading target conflicts with a prior publication')
        return relative

    def target(self, book: Candidate) -> str:
        self.guard()
        return self.choose_target(book, self.records())

    def save(self, records: dict[str, Record]) -> None:
        self.guard()
        self.directory(self.private)
        check_effect()
        atomic_yaml(self.journal, {'schema': 1, 'issues': records})

    def publish(self, book: Candidate, expected_target: str | None) -> PublicationStatus:
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.guard()
            records = self.records()
            prior = reservation(records, book.asset, book.issue_key)
            if prior is not None:
                return reservation_status(prior)
            relative = self.choose_target(book, records)
            if expected_target is not None and relative != expected_target:
                raise LibraryError('Reading target differs from the approved path')
            target = self.root / target_path(relative)
            for parent in (target.parent.parent, target.parent):
                if parent.exists() or parent.is_symlink():
                    self.directory(parent)
            if target.exists() or target.is_symlink():
                raise LibraryError('Unmanaged reading target already exists')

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
            self.directory(target.parent.parent, create=True)
            self.directory(target.parent, create=True)
            if target.exists() or target.is_symlink():
                self.clear_temporary(book)
                raise LibraryError('Unmanaged reading target already exists')
            records[book.issue_key] = {'asset': book.asset, 'sha256': book.sha256,
                                      'target': relative, 'previous': '', 'pending': True}
            self.save(records)
            self.guard()
            self.directory(target.parent.parent)
            self.directory(target.parent)
            check_effect()
            try:
                os.link(temporary, target)
            except FileExistsError as exc:
                raise LibraryError('Unmanaged reading target already exists') from exc
            sync_dir(target.parent)
            records[book.issue_key]['pending'] = False
            self.save(records)
            self.clear_temporary(book)
            return 'published'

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
        stamp = next((entry for entry in entries if entry not in self.done), None)
        if stamp is None:
            return None
        publisher.guard()
        asset_id, expected_hash, target = stamp
        selected = select_candidate(self.catalog, self.library, asset_id, publisher.records(), allow_integrals=True)
        if isinstance(selected, Candidate):
            if selected.sha256 != expected_hash:
                raise LibraryError('Reading source differs from the approved CBZ hash')
            status = publisher.publish(selected, target)
        else:
            status = reservation_status(selected)
        self.done.add(stamp)
        if status == 'uncertain':
            emit(service='library', stage='local', queue='reading', code='degraded',
                 detail=PUBLICATION_DETAILS[status], refs=[{'kind': 'asset', 'id': asset_id}])
        return asset_id if status == 'published' else None


def main() -> None:
    parser = argparse.ArgumentParser(description='Plan reading publication without writing files')
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--include-integrals', action='store_true', help='Preview integral candidates for an exact list')
    parser.add_argument('asset', nargs='*')
    args = parser.parse_args()
    publisher = configured(args.state)
    if not args.asset:
        parser.error('Provide at least one asset to preview')
    catalog = Catalog(args.state)
    for asset_id in args.asset:
        try:
            if not HASH.fullmatch(asset_id):
                raise LibraryError('Invalid asset SHA-256')
            if publisher is not None:
                publisher.guard()
            records = publisher.records() if publisher else {}
            selected = select_candidate(catalog, args.library, asset_id, records,
                                        allow_integrals=args.include_integrals)
            if isinstance(selected, Candidate):
                result: dict[str, Any] = {'asset': asset_id, 'sha256': selected.sha256,
                    'source': str(selected.source), 'target': ReadingPublisher.choose_target(selected, records),
                    'family': selected.family, 'series': selected.series, 'issue': selected.issue,
                    'disposition': 'candidate'}
                if selected.integral:
                    result['integral'] = True
            else:
                result = {'asset': asset_id, 'sha256': selected['sha256'], 'target': selected['target'],
                          'disposition': reservation_status(selected)}
        except (LibraryError, OSError) as exc:
            result = {'asset': asset_id, 'disposition': 'withheld', 'reason': str(exc)}
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
