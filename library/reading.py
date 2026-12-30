"""Publish a bounded list of committed CBZ copies to a reader-facing library."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Literal, TypedDict, cast

from library.work_items import WorkHeld, WorkRefused, WorkWait
from library.admission import admission_path, eligible_asset, projection, verify_admission
from library.catalog import Catalog
from library import content_screen, operator_names
from library.french_metadata import parse_album_special, special_album_url
from library.locking import check_effect
from library.operational_state import CopyOperations, ProviderCache
from library.primitives import LibraryError, atomic_yaml, digest, lock, sync_dir, yaml_bytes
from library.reader_inputs import FileIdentity, fingerprint, sha256, verify_source_identity
from library.reading_adult import adult_metadata, adult_origin, copy_adult
from library.reading_journal import JournalCache, read_journal
from library.reading_names import FAMILY_ROOTS, ONE_SHOTS, ReadingName, path_key, qualified_names
from library.reading_relocation import ReadingRelocation
from library.work_enrichment import accepted_bedetheque_albums, rejected_album_page
from library.work_identity import normalized


FAMILIES = FAMILY_ROOTS
COMIC_FAMILIES = ('BD', 'Manga', 'Comics', 'BD_X18')
COMIC_STATUSES = ('identified', 'series_identified')
IDENTITY_CONFLICTS = frozenset(('family', 'series', 'number', 'integral'))
UNCONFIRMED_FAMILY_OR_QUALIFIERS = 'Reading family or qualifiers are unconfirmed'
UNCONFIRMED_SERIES = 'Reading series is unconfirmed'
UNCONFIRMED_NUMBER = 'Reading issue number is missing or ambiguous'
HASH = re.compile('[0-9a-f]{64}')
MAX_PILOT = 50
ISSUE_KEY = re.compile('[0-9a-f]{64}:[0-9a-f]{64}')
MAX_READING_JOURNAL_BYTES = 16 * 1024**2
MAX_NAME_KEYS_BYTES = MAX_READING_JOURNAL_BYTES


class ReadingFamilyUnconfirmed(LibraryError):
    """The accepted work does not yet have a readable comic family."""


UNRESOLVED_ALTERNATE_COPY = 'Reading issue has an unresolved alternate copy'


class PublicationWithdrawn(LibraryError):
    """The selected copy lost its right to publish after the selection."""


class ReadingSelectionPending(LibraryError):
    """Choose a reading copy before publishing an alternate."""


class ReadingAdultConflict(LibraryError):
    """The asset's adult classification requires review."""


class ReadingPeriodicalConflict(LibraryError):
    """Another asset already owns this adult periodical issue."""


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


def named_reservation(records: dict[str, Record], book: Candidate,
                      locations: dict[str, tuple[str, str]],
                      legacy_keys: dict[str, str]) -> Record | None:
    def verify(prior: Record | None) -> Record | None:
        if (prior is not None and prior['asset'] != book.asset and book.naming().chapter
                and not (book.naming().volume or book.naming().issue)):
            raise WorkHeld('Reading chapter is reserved for a different asset', reason='conflict_wait')
        if (prior is not None and prior['asset'] != book.asset and book.family == 'Periodical'
                and book.naming().is_adult):
            raise ReadingPeriodicalConflict('Adult periodical issue is reserved for a different asset')
        return prior

    prior = reservation(records, book.asset, book.issue_key)
    if prior is not None:
        return verify(prior)
    for key, (_, alias) in locations.items():
        if alias == book.issue_key:
            return verify(records[key])
    legacy = book.legacy_issue_key
    if legacy == book.issue_key:
        return verify(next((records[key] for key, fallback in legacy_keys.items() if fallback == legacy), None))
    if legacy not in locations or not locations[legacy][1]:
        return verify(records.get(legacy))
    return None


def reservation_status(record: Record) -> Literal['already_published', 'uncertain']:
    # In v1 a pending replacement proves a prior publication. A pending initial
    # link could have succeeded before interruption, even if its file vanished.
    return 'uncertain' if record['pending'] and not record['previous'] else 'already_published'


def target_path(relative: str) -> Path:
    path = Path(relative)
    if (path.is_absolute() or len(path.parts) != 3 or '..' in path.parts
            or path.parts[0] not in FAMILIES.values() or path.suffix != '.cbz'
            or str(path) != relative or any(part.startswith('.') for part in path.parts)):
        raise LibraryError('Invalid reading target path')
    return path


def target_series(path: Path) -> tuple[str, str]:
    return path.parts[0], normalized(path.parts[1], 'series')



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
    name: ReadingName | None = None
    source_identity: FileIdentity | None = None
    exact: bool = False  # The operator approved this path: never publish at another one.
    exposure: Callable[[], AbstractContextManager[None]] = field(default=nullcontext, compare=False, repr=False)

    def naming(self) -> ReadingName:
        if self.name is not None:
            return self.name
        if self.integral:
            return ReadingName(self.family, self.series, self.title, issue=self.issue, kind='integral')
        if self.family == 'Periodical':
            return ReadingName(self.family, self.series, issue=self.issue, kind='periodical')
        return ReadingName(self.family, self.series, self.title,
                           issue=self.issue if self.family == 'Comics' else '',
                           volume=self.issue if self.family != 'Comics' else '')

    @property
    def legacy_issue_key(self) -> str:
        name = self.naming()
        if name.chapter and not (name.volume or name.issue):
            return self.issue_key
        return issue_key(self.family, self.series, self.issue, self.integral)

    @property
    def series_key(self) -> str:
        name = self.naming()
        if name.kind == 'one-shot':
            return digest([self.family, 'one-shot', normalized(name.title, 'title')])
        if name.year:
            return digest([self.family, normalized(self.series, 'series'), name.year])
        return series_key(self.family, self.series)

    @property
    def issue_key(self) -> str:
        name = self.naming()
        if name.kind == 'one-shot':
            return self.series_key + ':' + digest(['one-shot'])
        if self.integral:
            return self.series_key + ':' + digest(['integral'])
        identifiers = [value for value in (name.volume, name.issue, name.chapter) if value]
        if not identifiers and name.kind in ('integral', 'special'):
            return self.series_key + ':' + digest(self.issue)
        if len(identifiers) == 1 and not name.chapter:
            return self.series_key + ':' + digest(self.issue)
        if name.kind == 'periodical' and self.issue:
            return self.series_key + ':' + digest(self.issue)
        return self.series_key + ':' + digest([name.volume, name.issue, name.chapter, name.month])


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
        raise WorkHeld('Reading publication requires a confirmed integral marker without a numbered contradiction', reason='identity_unknown')
    return next(iter(ordinals), '')


def candidate(catalog: Catalog, library: Path, asset_id: str, *, operation: str = '',
              require_selection: bool = False, allow_integrals: bool = False) -> Candidate:
    selected = select_candidate(catalog, library, asset_id, {}, operation=operation,
                                require_selection=require_selection, allow_integrals=allow_integrals)
    assert isinstance(selected, Candidate)
    return selected


def select_candidate(catalog: Catalog, library: Path, asset_id: str, records: dict[str, Record], *,
                     operation: str = '', require_selection: bool = False,
                     allow_integrals: bool = False, allow_catalogue_one_shots: bool = False,
                     allow_scan_review: bool = False,
                     locations: dict[str, tuple[str, str]] | None = None,
                     legacy_keys: dict[str, str] | None = None) -> Candidate | Record:
    prior = reservation(records, asset_id)
    if prior is not None:
        return prior
    store = catalog.backend()
    state = store.working_set('publish', {'assets': [asset_id]}, media=False)
    asset = state['assets'].get(asset_id)
    if asset is None:
        raise WorkRefused('Asset is not eligible for reading publication')
    if content_screen.publication_blocked(state, asset_id):
        raise content_screen.ScreenedPublication()
    book = describe_asset(catalog, asset_id, asset, allow_integrals=allow_integrals,
                          allow_catalogue_one_shots=allow_catalogue_one_shots)
    prior = named_reservation(records, book, locations or {}, legacy_keys or {})
    if prior is not None:
        return prior
    if not eligible_asset(asset):
        raise WorkRefused('Asset is not eligible for reading publication')
    admission = asset.get('admission', {})
    selection = asset.get('reader_selection') or {}
    if operation and admission.get('operation') != operation:
        raise LibraryError('Reading admission changed after discovery')
    review = selection.get('review')
    if require_selection and review and not (allow_scan_review and review == 'pages_differ'):
        raise ReadingSelectionPending(UNRESOLVED_ALTERNATE_COPY)
    # An approved name is an identified work, also for a periodical.
    status = 'periodical' if book.family == 'Periodical' and not operator_names.approved(asset) else 'classified'
    if admission.get('status') != status or selection.get('duplicate_of'):
        raise WorkHeld('Reading publication requires a classified issue without a conflict', reason='identity_unknown')
    if projection({'assets': {asset_id: asset}}, asset_id)['signature'] != admission.get('signature'):
        raise WorkHeld('Current metadata does not match the committed admission', reason='identity_unknown')
    if book.naming().kind == 'one-shot':
        work_result = asset['work_result']
        albums = set(accepted_bedetheque_albums(work_result))
        if albums:
            cache = ProviderCache(store.directory, str((store.directory / 'library-provider-cache').absolute()))
            for url in albums:
                page = cache.get(url)
                if not page or page.get('status') != 'ok':
                    continue
                body = page.get('body', '')
                if not rejected_album_page(work_result, url, body) and parse_album_special(body):
                    raise WorkRefused('Special edition is not a reading one-shot')
    verify_admission(CopyOperations(store._database, 'admission'), asset_id, admission)
    source = admission_path(library, admission['target']) / 'book.cbz'
    artifact = admission['manifest'].get('book.cbz', '')
    if not HASH.fullmatch(artifact) or source.is_symlink() or not source.is_file():
        raise LibraryError('Committed reading CBZ is missing or invalid')
    identity = fingerprint(source)
    recorded = admission.get('transformation', {}).get('installed_file_identity')
    return replace(book, sha256=artifact, source=source, source_identity=identity if list(identity) == recorded else None,
                   exposure=lambda: content_screen.publication_clear(catalog, asset_id, first=True))


def is_adult_asset(catalog: Catalog, asset: dict[str, Any]) -> bool:
    work = asset.get('work_result', {})
    fields = work.get('work', {})
    if work.get('status') == 'identified':
        fields = {**fields, **asset.get('overrides', {})}
    if fields.get('family') == 'BD_X18' or adult_metadata(work):
        return True
    origin_ids = asset.get('origins', [])
    return bool(origin_ids) and adult_origin(catalog.backend().get_many('origins', origin_ids, media=False))


def describe_asset(catalog: Catalog, asset_id: str, asset: dict[str, Any], *,
                   allow_integrals: bool, allow_catalogue_one_shots: bool = False,
                   proofs: dict[str, dict[str, Any]] | None = None) -> Candidate:
    work = asset.get('work_result', {})
    status = work.get('status')
    conflicts = work.get('field_conflicts', {})
    if (status not in (*COMIC_STATUSES, 'periodical') or set(conflicts) & IDENTITY_CONFLICTS):
        raise WorkHeld('Reading publication requires an identified issue without a conflict', reason='identity_unknown')
    fields = work['work']
    if status == 'identified':
        fields = {**fields, **asset.get('overrides', {})}
    if work.get('reason_code') == operator_names.REASON:
        origins = catalog.backend().get_many('origins', asset.get('origins') or [], media=False)
        if (work.get('operator_name') or {}).get('standard'):
            # An adult package also makes its members adult.
            parents = [origin['parent_origin'] for origin in origins.values() if origin.get('parent_origin')]
            origins.update(catalog.backend().get_many('origins', parents, media=False))
        name = operator_names.reading_name(work, fields, origins)
        return Candidate(asset_id, '', Path(), name.family, name.series, fields.get('number') or '',
                         name.title, name=name, exact=True)
    proof = (qualified_names() if proofs is None else proofs).get(asset_id, {})
    family, series, raw_number = (fields.get(field) for field in ('family', 'series', 'number'))
    title = fields.get('title') if 'title' not in conflicts else ''
    title = title if isinstance(title, str) else ''
    series = series if isinstance(series, str) else ''
    integral = fields.get('integral')
    adult_periodical = False
    if status == 'periodical':
        from library.periodicals import ADULT_FILE_METHOD, ADULT_TITLES, PERIODICAL_TITLES

        adult_periodical = series in ADULT_TITLES.values()
        if (work.get('reason_code') != 'periodical_file_evidence'
                or not (adult_periodical or series in PERIODICAL_TITLES.values())
                or set(proof) - {'reference', 'month'}):
            raise LibraryError('Periodical requires qualified file evidence')
        if adult_periodical:
            qualified = work.get('periodical_qualification') or {}
            month = qualified.get('month')
            if ((qualified.get('method') != ADULT_FILE_METHOD and not (month or qualified.get('issn')))
                    or (month and proof.get('month') not in (None, month))):
                raise LibraryError('Adult periodical requires qualified file evidence')
            if month:
                proof = {**proof, 'month': month}
        family = 'Periodical'
    elif family not in COMIC_FAMILIES:
        raise ReadingFamilyUnconfirmed(UNCONFIRMED_FAMILY_OR_QUALIFIERS)
    elif 'month' in proof:
        raise WorkHeld(UNCONFIRMED_FAMILY_OR_QUALIFIERS, reason='identity_unknown')
    adult = is_adult_asset(catalog, asset)
    if adult_periodical and not adult:
        raise LibraryError('Adult periodical requires a qualified adult source')
    if not adult and 'adult' in conflicts:
        # Spec 0003: hold a conflicting category for review; never publish it in a general root.
        raise ReadingAdultConflict('Adult classification conflict is held for review')
    series_proof = work.get('series_proof', {})
    from library.private_units import CHAPTER_ACCEPTED, CHAPTER_METHOD
    if work.get('reason_code') == CHAPTER_ACCEPTED:
        if (status != 'series_identified' or not adult or family != 'BD_X18'
                or series_proof.get('method') != CHAPTER_METHOD
                or series_proof.get('series') != series or series_proof.get('number') != raw_number
                or not isinstance(raw_number, str) or not re.fullmatch(r'[0-9]{1,4}', raw_number)
                or integral or set(proof) - {'reference'}):
            raise WorkHeld('Reading chapter requires qualified series and number', reason='identity_unknown')
        name = ReadingName(family, series, chapter=raw_number, adult=True)
        name.target()
        return Candidate(asset_id, '', Path(), family, series, raw_number, '', name=name)
    supporting = series_proof.get('records', [])
    standalone = (status == 'series_identified'
                  and work.get('reason_code') == 'series_proof_accepted'
                  and series_proof.get('method') == 'printed-series-volume-abc-v1'
                  and series_proof.get('checks') == [] and bool(supporting)
                  and all(isinstance(row, dict) and not row.get('series') and not row.get('edition_number')
                          and normalized(row.get('title'), 'title') == normalized(title, 'title')
                          for row in supporting))
    unnumbered = not integral and raw_number in ('', None) and set(proof) <= {'reference', 'standalone'}
    standalone_fields = (bool(title) and unnumbered
                         and (not series or normalized(series, 'series') == normalized(title, 'title')))
    albums = tuple(accepted_bedetheque_albums(work)) if status == 'identified' and unnumbered else ()
    catalogue_title = (title or series) if 'title' not in conflicts else ''
    catalogue_one_shot = allow_catalogue_one_shots and bool(albums and catalogue_title.strip())
    if proof.get('standalone') or standalone or catalogue_one_shot:
        if not catalogue_one_shot and (not standalone_fields or (status != 'identified' and not standalone)):
            raise WorkHeld('Standalone proof contradicts the accepted work', reason='identity_unknown')
        if (any(special_album_url(url) for url in albums)
                or any(row.get('source') == 'bedetheque' and row.get('special_edition') is True
                       for row in work.get('concordant_candidates', []))):
            raise WorkRefused('Special edition is not a reading one-shot')
        if catalogue_one_shot:
            title = catalogue_title
        return Candidate(asset_id, '', Path(), family, series, '', title,
                         name=ReadingName(family, title=title, kind='one-shot', adult=adult))
    if not normalized(series, 'series'):
        raise WorkHeld(UNCONFIRMED_SERIES, reason='identity_unknown')
    if status != 'identified':
        title = ''
    issue = ''
    if integral:
        if (integral is not True or not allow_integrals or status != 'identified'
                or (asset.get('reader_selection') or {}).get('review')
                or set(proof) - {'reference', 'year'}):
            raise WorkHeld('Reading publication requires a confirmed integral', reason='identity_unknown')
        origins = catalog.backend().get_many('origins', asset['origins'], media=False)
        issue = integral_ordinal(origins, asset_id)
        name = ReadingName(family, series, title, year=proof.get('year'), issue=issue, kind='integral')
    else:
        if isinstance(raw_number, bool) or not re.fullmatch(r'[0-9]{1,6}(?:[.,][0-9]{1,4}|[a-zA-Z])?', str(raw_number).strip()):
            raise WorkHeld(UNCONFIRMED_NUMBER, reason='identity_unknown')
        issue = normalized(raw_number, 'number')
        if status == 'periodical':
            name = ReadingName(family, series, issue=issue, month=proof.get('month', ''), kind='periodical')
        else:
            primary: Literal['issue', 'volume'] = 'issue' if family == 'Comics' else 'volume'
            tokens = {field: normalized(proof[field], 'number') for field in ('volume', 'issue', 'chapter') if field in proof}
            if primary in tokens and tokens[primary] != issue:
                raise WorkHeld('Reading qualifier contradicts the accepted number', reason='identity_unknown')
            if any(value == issue for field, value in tokens.items() if field != primary):
                raise WorkHeld('Reading qualifier repeats the accepted number', reason='identity_unknown')
            tokens[primary] = issue
            name = ReadingName(family, series, title, year=proof.get('year'), **tokens)
    name = replace(name, adult=adult)
    name.target()
    return Candidate(asset_id, '', Path(), family, series, issue, title, bool(integral), name)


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
        raise WorkWait('Reading root is not the expected writable NFS mount', reason='nas_unavailable')


class ReadingPublisher:
    def __init__(self, root: Path, state: Path, *, check_mount: Callable[[], None],
                 owner: int | None = None, paused: bool = False):
        self.root, self.state, self.check_mount = root, state, check_mount
        self.owner = os.getuid() if owner is None else owner
        self.paused = paused
        self.private = root / '.booksys'
        self.journal = self.private / 'reading.yaml'
        self.names = self.private / 'reading-name-keys.yaml'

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

    def publication_guard(self) -> None:
        from library.primitives import LibraryLockBusy

        if self.paused:
            raise LibraryLockBusy('Reading publication is paused for relocation')
        self.guard()

    def records(self, *, cache: JournalCache | None = None) -> dict[str, Record]:
        if not self.private.exists() and not self.private.is_symlink():
            return {}
        self.directory(self.private)
        if not self.journal.exists() and not self.journal.is_symlink():
            return {}
        self.check_file(self.journal)
        return read_journal(self.journal, MAX_READING_JOURNAL_BYTES,
                            'Invalid reading publication journal', self._validate_records, cache)

    @staticmethod
    def _validate_records(value: object) -> dict[str, Record]:
        if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('issues'), dict):
            raise LibraryError('Invalid reading publication journal')
        records = value['issues']
        for key, record in records.items():
            if (not isinstance(key, str) or not ISSUE_KEY.fullmatch(key)
                    or not isinstance(record, dict)
                    or set(record) != {'asset', 'sha256', 'target', 'previous', 'pending'}
                    or not isinstance(record['pending'], bool)
                    or not all(isinstance(record[field], str) for field in ('asset', 'sha256', 'target', 'previous'))
                    or not HASH.fullmatch(record['asset']) or not HASH.fullmatch(record['sha256'])
                    or record['previous'] and not HASH.fullmatch(record['previous'])):
                raise LibraryError('Invalid reading publication journal record')
            target_path(record['target'])
        return cast(dict[str, Record], records)

    def name_keys(self, *, cache: JournalCache | None = None) -> dict[str, str]:
        if not self.names.exists() and not self.names.is_symlink():
            return {}
        self.directory(self.private)
        self.check_file(self.names)
        return read_journal(self.names, MAX_NAME_KEYS_BYTES,
                            'Invalid reading name key journal', self._validate_name_keys, cache)

    @staticmethod
    def _validate_name_keys(value: object) -> dict[str, str]:
        if (not isinstance(value, dict) or set(value) != {'schema', 'keys'} or value['schema'] != 1
                or not isinstance(keys := value['keys'], dict)
                or any(not isinstance(item, str) or not ISSUE_KEY.fullmatch(item)
                       for pair in keys.items() for item in pair)):
            raise LibraryError('Invalid reading name key journal')
        return cast(dict[str, str], keys)

    def legacy_keys(self, records: dict[str, Record], *, cache: JournalCache | None = None) -> dict[str, str]:
        # A stopped attempt can leave an intent before its publication receipt.
        return {key: legacy for key, legacy in self.name_keys(cache=cache).items() if key in records}

    def check_file(self, path: Path) -> None:
        status = path.lstat()
        if not stat.S_ISREG(status.st_mode) or status.st_uid != self.owner or status.st_mode & 0o022:
            raise LibraryError('Unmanaged reading file')

    @staticmethod
    def choose_target(book: Candidate, records: dict[str, Record],
                      locations: dict[str, tuple[str, str]] | None = None,
                      legacy_keys: dict[str, str] | None = None) -> str:
        locations = locations or {}
        legacy_keys = legacy_keys or {}
        prior = named_reservation(records, book, locations, legacy_keys)
        if prior is not None:
            return next((target for key, (target, _) in locations.items()
                         if records[key] == prior), prior['target'])
        if book.naming().year is None and book.naming().kind not in ('one-shot', 'periodical'):
            legacy_series = series_key(book.family, book.series) + ':'
            if (any(key.startswith(legacy_series) and alias and not alias.startswith(legacy_series)
                    for key, (_, alias) in locations.items())
                    or any(legacy.startswith(legacy_series) and not key.startswith(legacy_series)
                           for key, legacy in legacy_keys.items())):
                raise WorkHeld('Reading series run needs a qualified start year', reason='identity_unknown', hold='conflict_wait')
        target = target_path(book.naming().target())
        prefix = book.series_key + ':'
        effective = {key: locations.get(key, (record['target'], '')) for key, record in records.items()}
        folders = {target_path(path).parent for key, (path, alias) in effective.items()
                   if key in locations and (alias or key).startswith(prefix)
                   and target_path(path).parts[0] == target.parts[0]}
        if len(folders) > 1:
            raise WorkHeld('Relocated series has conflicting folders', reason='conflict_wait')
        folder = next(iter(folders), target.parent)
        folder_key = path_key(str(folder))
        if folder.name != ONE_SHOTS and any(
                path_key(str(target_path(path).parent)) == folder_key
                for key, (path, alias) in effective.items() if not (alias or key).startswith(prefix)):
            raise WorkHeld('Reading series folder conflicts with a different series', reason='conflict_wait')
        filename = target.name
        if folder != target.parent:
            filename = folder.name + filename.removeprefix(target.parent.name)
        relative = (folder / filename).as_posix()
        reserved_paths = {record['target'] for record in records.values()}
        reserved_paths.update(path for path, _ in effective.values())
        relative_key = path_key(relative)
        if any(path_key(reserved) == relative_key for reserved in reserved_paths):
            raise WorkHeld('Reading target conflicts with a prior publication', reason='conflict_wait')
        return relative

    def locations(self, records: dict[str, Record] | None = None, *,
                  cache: JournalCache | None = None) -> dict[str, tuple[str, str]]:
        records = self.records() if records is None else records
        return ReadingRelocation.combined(self, records, cache)

    def target(self, book: Candidate) -> str:
        self.guard()
        records = self.records()
        return self.choose_target(book, records, self.locations(records), self.legacy_keys(records))

    def save(self, records: dict[str, Record], *, cache: JournalCache | None = None) -> None:
        self.guard()
        self.directory(self.private)
        check_effect()
        value = {'schema': 1, 'issues': records}
        raw = atomic_yaml(self.journal, value, max_bytes=MAX_READING_JOURNAL_BYTES)
        if cache is not None and raw is not None:
            # Cache only the exact committed bytes. A different writer forces a fresh parse.
            cache[self.journal] = (hashlib.sha256(raw).digest(), self._validate_records(value))

    @staticmethod
    def check_integral(book: Candidate, relative_path: Path, records: dict[str, Record],
                       locations: dict[str, tuple[str, str]]) -> None:
        if book.integral:
            series = target_series(relative_path)
            integral_suffix = ':' + book.issue_key.partition(':')[2]
            if any(key.endswith(integral_suffix)
                   and target_series(Path(locations.get(key, (record['target'], ''))[0])) == series
                   for key, record in records.items()):
                raise WorkHeld('Reading publication contains multiple integrals for a series', reason='conflict_wait',
                               hold='reading_integral_conflict')

    def publish(self, book: Candidate, expected_target: str | None, *,
                eligible: Callable[[], bool] | None = None,
                cache: JournalCache | None = None) -> PublicationStatus:
        with lock(self.state / 'reading-copy.lock', blocking=False):
            self.publication_guard()
            # An operator exclusion takes the same lock, so this answer holds until the receipt.
            if eligible is not None and not eligible():
                raise PublicationWithdrawn('Operator excluded this duplicate before its publication')
            # Start fresh under the lock. Reuse validation only for identical journal bytes.
            if cache is None:
                cache = {}
            # Only the new issue changes. Keep the prior snapshot intact on failure.
            records = self.records(cache=cache).copy()
            locations = self.locations(records, cache=cache)
            legacy_keys = self.legacy_keys(records, cache=cache)
            prior = named_reservation(records, book, locations, legacy_keys)
            if prior is not None:
                return reservation_status(prior)
            relative = self.choose_target(book, records, locations, legacy_keys)
            if expected_target is None and book.exact:
                expected_target = book.naming().target()
            if expected_target is not None and relative != expected_target:
                raise WorkHeld('Reading target differs from the approved path', reason='conflict_wait')
            relative_path = target_path(relative)
            self.check_integral(book, relative_path, records, locations)
            target = self.root / relative_path
            try:
                ReadingRelocation(self).collision(target)
            except LibraryError as exc:
                raise WorkHeld(str(exc), reason='conflict_wait') from exc
            for parent in (target.parent.parent, target.parent):
                if parent.exists() or parent.is_symlink():
                    self.directory(parent)

            keys: dict[str, str] | None = None
            if book.issue_key != book.legacy_issue_key:
                intents = self.name_keys(cache=cache)
                if intents.get(book.issue_key, book.legacy_issue_key) != book.legacy_issue_key:
                    raise LibraryError('Reading name key differs from the recorded intent')
                keys = {key: legacy for key, legacy in intents.items() if key in records}
                keys[book.issue_key] = book.legacy_issue_key
                if len(yaml_bytes({'schema': 1, 'keys': keys})) > MAX_NAME_KEYS_BYTES:
                    raise LibraryError('YAML exceeds its journal size limit')
            # False is the larger of the two persisted YAML boolean spellings.
            records[book.issue_key] = {'asset': book.asset, 'sha256': book.sha256,
                                      'target': relative, 'previous': '', 'pending': False}
            if len(yaml_bytes({'schema': 1, 'issues': records})) > MAX_READING_JOURNAL_BYTES:
                raise LibraryError('YAML exceeds its journal size limit')
            self.directory(self.private, create=True, mode=0o700)
            temporary = self.temporary(book)
            self.clear_temporary(book)
            check_effect()
            mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            try:
                adult = book.naming().is_adult
                if any(path.is_symlink() for path in book.source.parents):
                    raise LibraryError('Symlink in reading source path')
                try:
                    before = (verify_source_identity(book.source, book.sha256, book.source_identity)
                              if adult else fingerprint(book.source))
                except LibraryError as exc:
                    raise LibraryError('Committed admission CBZ digest changed') from exc
                with (os.fdopen(os.open(book.source, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as source,
                      os.fdopen(os.open(temporary, mode, 0o644), 'wb') as copied):
                    if adult:
                        copy_adult(source, copied)
                    else:
                        shutil.copyfileobj(source, copied)
                    copied.flush()
                    os.fsync(copied.fileno())
                installed_identity = fingerprint(temporary)
                artifact = sha256(temporary)
                if fingerprint(book.source) != before or (not adult and artifact != book.sha256):
                    raise LibraryError('Committed admission CBZ digest changed')
                records[book.issue_key]['sha256'] = artifact
                self.guard()
                self.directory(target.parent.parent, create=True)
                self.directory(target.parent, create=True)
                if target.exists() or target.is_symlink():
                    raise WorkHeld('Unmanaged reading target already exists', reason='conflict_wait')
                with book.exposure():
                    if keys is not None:
                        atomic_yaml(self.names, {'schema': 1, 'keys': keys}, max_bytes=MAX_NAME_KEYS_BYTES)
                    records[book.issue_key]['pending'] = True
                    self.save(records)
                    self.guard()
                    self.directory(target.parent.parent)
                    self.directory(target.parent)
                    check_effect()
                    if fingerprint(temporary) != installed_identity:
                        raise LibraryError('Reading CBZ changed before installation')
                    try:
                        os.link(temporary, target)
                    except FileExistsError as exc:
                        raise WorkHeld('Unmanaged reading target already exists', reason='conflict_wait') from exc
                    sync_dir(target.parent)
                    # Adding a hard link changes ctime. The installed name must keep the
                    # verified device, inode, size and mtime.
                    if fingerprint(target)[:4] != installed_identity[:4]:
                        raise LibraryError('Installed reading CBZ changed')
                    records[book.issue_key]['pending'] = False
                    self.save(records, cache=cache)
            finally:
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
    pause = os.environ.get('BOOKSYS_READING_PUBLICATION_PAUSE', '0')
    if pause not in ('0', '1'):
        raise LibraryError('Reading publication pause must be 0 or 1')
    return ReadingPublisher(root, state, check_mount=lambda: require_reading_mount(root, source),
                            owner=int(uid), paused=pause == '1')



def main() -> None:
    parser = argparse.ArgumentParser(description='Preview reading publication or apply an approved historical list')
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--include-integrals', action='store_true', help='Preview integral candidates for an exact list')
    parser.add_argument('--exact-manifest', type=Path, help='Preview an approved historical publication list')
    parser.add_argument('--manifest-sha256', help='SHA-256 of the approved exact manifest')
    parser.add_argument('--apply-exact', action='store_true', help='Publish the approved manifest once')
    parser.add_argument('asset', nargs='*')
    args = parser.parse_args()
    publisher = configured(args.state)
    if args.exact_manifest is not None:
        from library.reading_exact import exact_manifest, publish_exact

        if args.asset or args.include_integrals or not args.manifest_sha256 or publisher is None:
            parser.error('Exact publication requires the reading mount, manifest digest, and no separate assets')
        try:
            entries = exact_manifest(args.exact_manifest, args.manifest_sha256)
            for receipt in publish_exact(Catalog(args.state), args.library, publisher, entries, apply=args.apply_exact):
                print(json.dumps(receipt, ensure_ascii=False), flush=True)
        except (LibraryError, OSError) as exc:
            parser.exit(1, str(exc) + '\n')
        return
    if args.apply_exact or args.manifest_sha256:
        parser.error('Exact publication options require an exact manifest')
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
            locations = publisher.locations(records) if publisher else {}
            legacy_keys = publisher.legacy_keys(records) if publisher else {}
            selected = select_candidate(catalog, args.library, asset_id, records,
                                        allow_integrals=args.include_integrals, locations=locations, legacy_keys=legacy_keys)
            if isinstance(selected, Candidate):
                result: dict[str, Any] = {'asset': asset_id, 'sha256': selected.sha256,
                    'source': str(selected.source),
                    'target': ReadingPublisher.choose_target(selected, records, locations, legacy_keys),
                    'family': selected.family, 'series': selected.series, 'issue': selected.issue,
                    'disposition': 'candidate'}
                if selected.integral:
                    result['integral'] = True
            else:
                effective = next((target for key, (target, _) in locations.items()
                                  if records[key] == selected), selected['target'])
                result = {'asset': asset_id, 'sha256': selected['sha256'], 'target': effective,
                          'disposition': reservation_status(selected)}
                if effective != selected['target']:
                    result['receipt_target'] = selected['target']
        except (LibraryError, OSError) as exc:
            result = {'asset': asset_id, 'disposition': 'withheld', 'reason': str(exc)}
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
