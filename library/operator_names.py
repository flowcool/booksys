"""Operator decisions: approved names and confirmed duplicates, for adult and standard files."""
from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass, replace
import hashlib
import io
import os
from pathlib import Path
import re
from typing import Any, TYPE_CHECKING
import unicodedata

from booksys_core.errors import LibraryLockBusy, ResultInputsChanged
from library import content_screen, series_blocks
from library.catalog import Catalog
from library.identification_limit import FIELD, manual_reason
from library.origins import source_retired
from library.primitives import LibraryError, lock, now
from library.reader_selection import outside_reading_scope
from library.reading_adult import adult_origin
from library.reading_names import FAMILY_ROOTS, ReadingName, path_key
from library.telegram_paths import ADULT_SCOPES
from library.work_identity import normalized
from library.work_items import WorkHeld

if TYPE_CHECKING:
    from library.reading import Candidate, ReadingPublisher, Record

REASON = 'operator_name'
METHOD = 'operator-name-v1'
FAMILY = 'BD_X18'  # The adult family. It is not the source: every adult scope uses it.
# The family only owns the series key. Scope, adult marking and screen do not depend on it.
FAMILIES = tuple(family for family in FAMILY_ROOTS if family != 'Periodical')
# A list row with one of these families gives a standard name. All other rows are adult.
STANDARD_FAMILIES = tuple(family for family in FAMILY_ROOTS if family != FAMILY)
UNNUMBERED_KINDS = ('integral', 'special')
DUPLICATE_REASON = 'operator_duplicate'
COLUMNS = frozenset(('decision', 'nom_final', 'auteur', 'serie', 'tome', 'chapitre', 'titre', 'asset'))
IDENTIFIED = ('identified', 'series_identified', 'periodical', 'webtoon')
MAX_LIST_BYTES = 8 * 1024**2
MAX_LABEL = 200
HASH = re.compile('[0-9a-f]{64}')


def approved(asset: dict[str, Any]) -> bool:
    """An approval is final: automatic identification must not replace it."""
    return bool((asset.get('work_result') or {}).get('reason_code') == REASON)


SOURCE_CHAPTER = 'explicit-source-chapter-v1'


def numbered_label(filename: str) -> tuple[str, str] | None:
    label = Path(filename).stem.replace('_', ' ')
    label = re.sub(r'^\s*\[[^]]+\]\s*|^[^@]*?™[️⃝]?\s*', '', label)
    label = unicodedata.normalize('NFKC', re.sub(r'\s+@\w+\s*$', '', label))
    match = re.fullmatch(r'(.+?)\s+(?:chapitre|chapter|ch)\.?\s*([0-9]{1,4})', label.strip(), re.I)
    if not match or not int(match[2]) or re.search(r'\b(?:chapitre|chapter|ch|tome|vol)\b', match[1], re.I):
        return None
    return ' '.join(match[1].split()), str(int(match[2]))


def source_chapter(state: dict[str, Any], key: str) -> dict[str, Any] | None:
    from library.private_units import CHAPTER_ACCEPTED

    asset = state['assets'][key]
    if (not name_required(state, key) or asset.get('overrides') or asset.get('contested')
            or (asset.get('work_result') or {}).get('field_conflicts')):
        return None
    origins = content_screen.linked_origins(state, key)
    if len(origins) != 1 or not in_scope(origins):
        return None
    origin = next(iter(origins.values()))
    receipt = origin.get('telegram') or {}
    filename = receipt.get('original_name') or ''
    if (origin.get('availability') != 'validated' or origin.get('sha256') != key or receipt.get('sha256') != key
            or origin.get('parent_origin') or not isinstance(filename, str)
            or not filename or not origin['path'].endswith('/' + str(receipt.get('message')) + '_' + filename)):
        return None
    if not any(origin['path'].startswith('telegram-archive/' + scope + '/')
               for scope in os.environ['BOOKSYS_OPERATOR_NAME_SOURCES'].split(',') if scope in ADULT_SCOPES):
        return None
    label = numbered_label(filename)
    if not label:
        return None
    series, number = label
    return {**(asset.get('work_result') or {}), 'status': 'series_identified', 'reason_code': CHAPTER_ACCEPTED,
            'work': {'family': FAMILY, 'series': series, 'number': number},
            'series_proof': {'method': SOURCE_CHAPTER, 'number': number, 'series': series}}


def name_required(state: dict[str, Any], key: str) -> bool:
    sources = os.getenv('BOOKSYS_OPERATOR_NAME_SOURCES', '')
    asset = state['assets'].get(key) or {}
    return bool(sources and asset) and (asset.get('work_result') or {}).get('status') not in IDENTIFIED and any(
        # Only direct origins: a bundle member has no name approval.
        scope and state['origins'].get(origin, {}).get('path', '').startswith('telegram-archive/' + scope + '/')
        for origin in asset.get('origins', ()) for scope in sources.split(','))


def duplicate(asset: dict[str, Any]) -> bool:
    """An operator-confirmed duplicate gets no further work. The row stays."""
    return asset.get('disposition') == 'exclude' and asset.get('disposition_reason') == DUPLICATE_REASON


def name_of(proof: dict[str, Any]) -> ReadingName:
    adult = not proof.get('standard')  # Earlier approvals have no mark and are adult.
    if proof['kind'] == 'one-shot':
        name = ReadingName(proof['family'], proof['series'], proof['title'], kind='one-shot', adult=adult)
    else:
        kind = proof['kind'] if proof['kind'] in UNNUMBERED_KINDS else 'numbered'
        if proof['family'] == 'Periodical' and kind == 'numbered':
            kind = 'periodical'
        name = ReadingName(proof['family'], proof['series'], proof['title'], volume=proof['volume'],
                           issue=proof.get('issue', ''), chapter=proof['chapter'], kind=kind, adult=adult)
    name.target()
    return name


def work_fields(proof: dict[str, Any]) -> dict[str, str]:
    """Derive the catalogue work from the approval.

    A chapter, integral or special number carries a mark, so it never equals a volume number.
    """
    number, issue, title = proof['volume'], proof.get('issue', ''), proof['title']
    if proof['kind'] == 'integral':
        number = 'i' + issue
    elif proof['kind'] == 'special':
        number = 'h' + (issue or ' ' + str(normalized(title, 'title')))
    elif issue:
        number = f'v{number}#{issue}' if number else issue
    if proof['chapter']:
        number += 'c' + proof['chapter']
    if proof['series'] and normalized(title, 'title') == normalized(proof['series'], 'series'):
        title = ''
    fields = {'family': proof['family'], 'series': proof['series'], 'number': number, 'title': title}
    return {key: value for key, value in fields.items() if value}


def comic_number(proof: dict[str, Any], number: Any) -> Any:
    """ComicInfo gets no marked number."""
    if proof.get('chapter') or proof.get('kind') in UNNUMBERED_KINDS:
        return None
    return proof['issue'] if proof.get('volume') and proof.get('issue') else number


def _kind(volume: str, chapter: str, issue: str = '') -> str:
    return 'chapter' if chapter else 'issue' if issue else 'volume' if volume else 'one-shot'


def _numbers(value: str) -> str:
    return '-'.join(str(normalized(part, 'number')) for part in re.split('[-–]', value)) if value else ''


def _standard_proof(row: dict[str, str], family: str) -> dict[str, Any]:
    """The list has one number column. `nom_final` says which number form it is."""
    number, chapter = row['tome'], row.get('chapitre', '')
    final = unicodedata.normalize('NFC', row['nom_final'])
    volume = re.search(r' v([0-9]+) #', final)
    forms = [('', number, chapter, '')]
    if chapter == '' and number:
        forms = [('', number, '', ''), (number, '', '', ''), ('', '', number, ''),
                 (number, volume[1] if volume else '', '', ''), (number, '', '', 'integral'),
                 (number, '', '', 'special')]
    elif chapter == '' and row['serie']:
        forms = [('', '', '', 'integral'), ('', '', '', 'special')]
    for issue, book, part, kind in forms:
        proof: dict[str, Any] = {'method': METHOD, 'standard': True, 'family': family, 'series': row['serie'],
                 'title': row['titre'], 'volume': book, 'issue': issue, 'chapter': part,
                 'kind': kind or _kind(book, part, issue)}
        try:
            if name_of(proof).target() != final:
                continue
            proof.update({key: _numbers(proof[key]) for key in ('volume', 'issue', 'chapter')})
            name_of(proof)
        except LibraryError:
            continue
        return proof
    raise LibraryError('nom_final differs from its fields')


def reading_name(result: dict[str, Any], fields: dict[str, Any],
                 origins: dict[str, dict[str, Any]]) -> ReadingName:
    """Build the reading name from the retained approval, or hold the asset."""
    held = WorkHeld('Operator-approved name is invalid or contradicts the work', reason='identity_unknown')
    proof = result.get('operator_name')
    standard = isinstance(proof, dict) and bool(proof.get('standard'))
    if (result.get('status') != 'identified' or result.get('identification_method') != METHOD
            or not isinstance(proof, dict) or proof.get('method') != METHOD
            or not all(isinstance(proof.get(key, '' if key == 'issue' else None), str)
                       for key in ('series', 'title', 'volume', 'issue', 'chapter'))
            or proof.get('kind') not in (*UNNUMBERED_KINDS,
                                         _kind(proof['volume'], proof['chapter'], proof.get('issue', '')))
            or proof.get('family') not in (STANDARD_FAMILIES if standard else FAMILIES)):
        raise held
    approval = proof.get('approval')
    if (not isinstance(approval, dict) or not HASH.fullmatch(str(approval.get('list_sha256', '')))
            or not str(approval.get('label') or '').strip()):
        raise held
    expected = work_fields(proof)
    if fields.get('integral') or any((fields.get(key) or '') != expected.get(key, '')
                                     for key in ('family', 'series', 'number', 'title')):
        raise held
    if in_scope(origins) == standard:
        raise held
    try:
        return name_of(proof)
    except LibraryError as exc:
        raise held from exc


def in_scope(origins: dict[str, dict[str, Any]]) -> bool:
    """An origin is in an adult source."""
    return adult_origin(origins, scopes=ADULT_SCOPES)


def read_list(path: Path) -> tuple[str, int, list[dict[str, Any]]]:
    """Validate the whole list before any write. Return its digest, size and selected rows."""
    from library.reading import target_path

    with path.open('rb') as stream:
        raw = stream.read(MAX_LIST_BYTES + 1)
    if len(raw) > MAX_LIST_BYTES:
        raise LibraryError('Approval list is too large')
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''), delimiter=';', strict=True)
    try:
        columns = set(reader.fieldnames or ())
        # A list with families can omit the chapters.
        if not COLUMNS - ({'chapitre'} if 'famille' in columns else set()) <= columns:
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
        family = row.get('famille', '')
        standard = family in STANDARD_FAMILIES
        if row['decision'] in ('OUI', 'DOUBLON') and not standard and family not in ('', FAMILY):
            raise LibraryError(f'Approval list line {line} has an unknown family')
        if row['decision'] == 'DOUBLON':
            kept = row.get('double_de', '')
            if kept and not HASH.fullmatch(kept):
                try:
                    target_path(kept)
                except LibraryError as exc:
                    raise LibraryError(f'Approval list line {line}: {exc}') from exc
            if kept and kept == asset:
                raise LibraryError(f'Approval list line {line} keeps the duplicate itself')
            selected.append({'asset': asset, 'kept': kept, 'standard': standard})
        if row['decision'] != 'OUI':
            continue
        try:
            if standard:
                proof = _standard_proof(row, family)
            else:
                volume, chapter = row['tome'], row.get('chapitre', '')
                proof = {'method': METHOD, 'kind': _kind(volume, chapter), 'series': row['serie'],
                         'title': row['titre'], 'volume': volume, 'chapter': chapter, 'family': FAMILY}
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
        selected.append({'asset': asset, 'author': row['auteur'], 'proof': proof,
                         'summary': row.get('synopsis', ''), 'genres': re.split(r'\s*[,|/]\s*', row.get('genres', ''))})
    return hashlib.sha256(raw).hexdigest(), len(rows), selected


def never_read(catalog: Catalog, peer: str, *, records: dict[str, Record] | None = None) -> bool:
    """Reading has not published this peer and never will."""
    from library.reading import configured, reservation

    if not outside_reading_scope(catalog.backend(), peer):
        return False
    if records is None:
        publisher = configured(catalog.directory)
        if publisher is None:
            return False
        records = publisher.records()
    return reservation(records, peer) is None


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
    """One read of the reading journal. A run reads it again after each change."""
    publisher: ReadingPublisher
    records: dict[str, Record]
    locations: dict[str, tuple[str, str]]
    legacy_keys: dict[str, str]
    reserved: frozenset[str]  # Every receipt, pending or not.
    confirmed: frozenset[str]  # Confirmed receipts with their file present.
    targets: dict[str, str]  # Reading path key to confirmed asset.


def _publications(catalog: Catalog, previous: Publications | None = None) -> Publications:
    """Read the journal. Return the previous read when its content did not change."""
    from library.reading import configured

    publisher = previous.publisher if previous else configured(catalog.directory)
    if publisher is None:
        raise LibraryError('Approval requires the reading root and its journal')
    publisher.guard()
    records, locations, legacy_keys = publisher.journal()
    if previous and records is previous.records:
        return previous
    confirmed: set[str] = set()
    targets: dict[str, str] = {}
    for key, record in records.items():
        current = locations.get(key, (record['target'], ''))[0]
        known = previous is not None and previous.targets.get(path_key(current)) == record['asset']
        if not record['pending'] and (known or (publisher.root / current).is_file()):
            confirmed.add(record['asset'])
            for target in (record['target'], current):
                targets[path_key(target)] = record['asset']
    return Publications(publisher, records, locations, legacy_keys,
                        frozenset(record['asset'] for record in records.values()),
                        frozenset(confirmed), targets)


def preview_series_blocks(catalog: Any, path: Path) -> dict[str, Any]:
    """Report what a rule file does to the recorded files. Change nothing."""
    from library.reading import reservation

    rules = series_blocks.load(path)
    publications = _publications(catalog)
    paths = {record['asset']: publications.locations.get(key, (record['target'], ''))[0]
             for key, record in publications.records.items()}
    found: dict[str, dict[str, list[dict[str, str]]]] = {rule.ident: {} for rule in rules.rules}
    for key in catalog.backend().telegram_assets(sorted({source for rule in rules.rules for source in rule.sources})):
        state = catalog.working_set('identify', {'assets': [key]}, media=False)
        asset = state['assets'].get(key)
        if asset is None or not (rule := series_blocks.match(rules, content_screen.linked_origins(state, key))):
            continue
        blocks = bool(content_screen.operator_rule(state, key, rules))
        if (record := reservation(publications.records, key)) is not None:
            delete = (blocks and isinstance(rule, series_blocks.TitleMatch)
                      and not duplicate(asset) and not record['pending'])
            outcome = 'would_delete' if delete else 'published'
        elif content_screen.operator_blocked(asset):
            outcome = 'already_blocked'
        elif content_screen.excluded(asset):
            outcome = 'already_screened'
        else:
            outcome = 'would_block' if blocks else 'not_changed'
        row = {'asset': key, 'names': ' | '.join(sorted({
            label for origin in content_screen.linked_origins(state, key).values()
            for label in series_blocks._labels({**origin, 'telegram': {
                **(origin.get('telegram') or {}), 'caption': ''}})}))}
        if key in paths:
            row['path'] = paths[key]
        found[rule].setdefault(outcome, []).append(row)
    return {'rules': {ident: {outcome: {'count': len(rows), 'files': rows} for outcome, rows in outcomes.items()}
                      for ident, outcomes in found.items()}}


def _book(asset: str, proof: dict[str, Any]) -> Candidate:
    from library.reading import Candidate

    name = name_of(proof)
    return Candidate(asset, '', Path(), name.family, name.series, work_fields(proof).get('number', ''),
                     name.title, name=name)


def _owned_family(book: Candidate, publications: Publications,
                  records: dict[str, Record]) -> str | None:
    """Adopt the one family that owns the series folder. Never guess."""
    from library.reading import series_key, target_path

    target = target_path(book.naming().target())
    if book.naming().kind == 'one-shot' or not book.naming().is_adult:
        return book.family  # A standard family has its own root. The list fixes it.
    owners = []
    for key, record in records.items():
        current, alias = publications.locations.get(key, (record['target'], ''))
        if path_key(str(target_path(current, intake=True).parent)) == path_key(str(target.parent)):
            owners.append(alias or key)
    if not owners:
        return book.family
    families = [family for family in FAMILIES
                if all(owner.startswith(series_key(family, book.series) + ':') for owner in owners)]
    return families[0] if len(families) == 1 else None


@dataclass
class Placement:
    outcome: str
    family: str = FAMILY
    path: str = ''  # The existing copy of the same work.


def _place(row: dict[str, Any], publications: Publications, listed: dict[str, Record]) -> Placement:
    """Predict where the reading worker would put this work, among receipts and earlier rows."""
    from library.reading import named_reservation, reservation

    records = {**listed, **publications.records}
    book = _book(row['asset'], row['proof'])
    family = _owned_family(book, publications, records)
    if family is None:
        return Placement('series_conflict')
    # A one-shot has no series folder to adopt, so compare the title in every family.
    # A standard list can name another family than the publication of the same work.
    one_shot = book.naming().kind == 'one-shot'
    standard = not book.naming().is_adult
    families = FAMILIES if one_shot else STANDARD_FAMILIES if standard else (family,)
    for value in families:
        variant = replace(book, family=value)
        # Across standard families, only a publication counts, not another row of the list.
        known = publications.records if standard and not one_shot and value != family else records
        try:
            prior = named_reservation(known, variant, publications.locations, publications.legacy_keys)
        except WorkHeld:
            prior = reservation(known, variant.asset, variant.issue_key)
        if prior is not None:
            if any(prior is record for record in listed.values()):
                return Placement('same_work_in_list', path=prior['target'])
            path = next((current for key, (current, _) in publications.locations.items()
                         if records[key] == prior), prior['target'])
            return Placement('work_already_published', path=path)
        # The same final name in another family is the same work, also when its key has another form.
        path = FAMILY_ROOTS[value] + '/' + book.naming().target().partition('/')[2]
        if standard and value != family and path_key(path) in publications.targets:
            return Placement('work_already_published', path=path)
    book = _book(row['asset'], {**row['proof'], 'family': family})
    try:
        target = publications.publisher.choose_target(
            book, records, publications.locations, publications.legacy_keys)
    except WorkHeld:
        return Placement('series_conflict')
    if target != book.naming().target():
        return Placement('path_differs', path=target)
    return Placement('approved', family, target)


def _list_record(listed: dict[str, Record], asset: str, proof: dict[str, Any], target: str) -> str:
    """Reserve the work of an approved row against the later rows of the list."""
    key = _book(asset, proof).issue_key
    listed[key] = {'asset': asset, 'sha256': '', 'target': target, 'previous': '', 'pending': False}
    return key


class PlacementIndex:
    """Place many rows. Each row reads only the works that share its asset, its series or its folder."""

    def __init__(self, publications: Publications):
        self.publications = publications
        self.listed: dict[str, Record] = {}
        self.records = dict(publications.records)  # Every receipt, and every row listed so far.
        self.order: dict[str, int] = {}
        self.names: defaultdict[str, set[str]] = defaultdict(set)
        self.folders: defaultdict[str, set[str]] = defaultdict(set)
        for key in self.records:
            self._add(key)

    def _location(self, key: str) -> tuple[str, str]:
        return self.publications.locations.get(key, (self.records[key]['target'], ''))

    def _add(self, key: str) -> None:
        record = self.records[key]
        self.order[key] = len(self.order)
        current, alias = self._location(key)
        for name in (key, alias, self.publications.legacy_keys.get(key, ''), record['asset']):
            self.names[name.partition(':')[0]].add(key)
        for path in (record['target'], current):
            self.folders[path_key(str(Path(path).parent))].add(key)

    def place(self, row: dict[str, Any]) -> Placement:
        from library.reading import series_key

        books = [_book(row['asset'], {**row['proof'], 'family': family}) for family in FAMILIES]
        names = {row['asset'], *(name for book in books for name in (book.series_key, series_key(book.family, book.series)))}
        keys = {key for name in names for key in self.names.get(name, ())}
        folders = {path_key(str(Path(path).parent)) for path in (
            *(book.naming().target() for book in books), *(self._location(key)[0] for key in keys))}
        keys.update(key for folder in folders for key in self.folders.get(folder, ()))
        near = sorted(keys, key=self.order.__getitem__)
        known = self.publications
        placement = _place(row, replace(
            known, records={key: known.records[key] for key in near if key in known.records},
            locations={key: known.locations[key] for key in near if key in known.locations},
            legacy_keys={key: known.legacy_keys[key] for key in near if key in known.legacy_keys}),
            {key: self.listed[key] for key in near if key in self.listed})
        if placement.outcome == 'approved':
            key = _list_record(self.listed, row['asset'], {**row['proof'], 'family': placement.family}, placement.path)
            self.records[key] = self.listed[key]
            self._add(key)
        return placement


def _listed_before(catalog: Catalog, rows: list[dict[str, Any]]) -> dict[str, Record]:
    """Rows approved by an earlier run keep their work, in any list order."""
    listed: dict[str, Record] = {}
    for row in rows:
        if 'proof' not in row or not HASH.fullmatch(row['asset']):
            continue
        asset = catalog.backend().get('assets', row['asset'], media=False)
        if asset and approved(asset):
            proof = asset['work_result']['operator_name']
            _list_record(listed, row['asset'], proof, name_of(proof).target())
    return listed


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
    if in_scope(content_screen.linked_origins(state, key)) == row['standard']:
        return 'not_standard_source' if row['standard'] else 'not_adult_source'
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
    proof: dict[str, Any] = {'kept_asset': kept, 'kept_target': next(
        (target for target, owner in publications.targets.items() if owner == kept), ''), 'approval': approval}
    if row['standard']:
        proof['standard'] = True  # Source retirement keeps the files, also when the scope changes later.
    proof['previous'] = {name: asset[name] for name in ('disposition', 'disposition_reason') if name in asset}
    asset.update(disposition='exclude', disposition_reason=DUPLICATE_REASON, operator_duplicate=proof)
    if not apply_changes:
        return 'excluded'
    # The reading worker holds this lock from its last check to the receipt.
    with lock(publications.publisher.state / 'reading-copy.lock'):
        if key in _publications(catalog, publications).reserved:
            return 'already_published'
        return _save(catalog, state, 'excluded', apply_changes=True)


def _save(catalog: Catalog, state: dict[str, Any], outcome: str, *, apply_changes: bool) -> str:
    if apply_changes:
        try:
            catalog.save(state, expected=state['revision'])
        except ResultInputsChanged:
            return 'inputs_changed'
        except LibraryLockBusy:
            return 'in_progress'  # A worker holds this asset. A later run takes the row.
    return outcome


def restore_duplicate(catalog: Catalog, key: str, *, apply_changes: bool) -> dict[str, Any]:
    """Reverse one duplicate exclusion. Never touch another exclusion."""
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        raise LibraryError('Unknown asset')
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if not duplicate(asset):
        raise LibraryError('Asset is not an operator duplicate')
    if source_retired(asset):
        raise LibraryError('The deletion of the files of this duplicate has started or is complete')
    previous = (asset.pop('operator_duplicate', None) or {}).get('previous', {})
    del asset['disposition'], asset['disposition_reason']
    asset.update(previous)
    outcome = _save(catalog, state, 'restored', apply_changes=apply_changes)
    return {'applied': apply_changes, 'asset': key, 'outcome': outcome}


def clear_content_block(catalog: Catalog, keys: list[str], *, label: str, reason: str,
                        apply_changes: bool) -> dict[str, Any]:
    """Remove the content exclusion of exact files that the operator checked. The screen stays active."""
    if not label.strip() or not reason.strip():
        raise LibraryError('A clearance requires a label and a reason')
    outcomes: dict[str, list[str]] = {}
    for key in dict.fromkeys(keys):
        outcome = _clear(catalog, key, label.strip(), reason.strip(), apply_changes=apply_changes)
        outcomes.setdefault(outcome, []).append(key)
    return {'applied': apply_changes, 'counts': {outcome: len(assets) for outcome, assets in outcomes.items()},
            'assets': outcomes}


def _clear(catalog: Catalog, key: str, label: str, reason: str, *, apply_changes: bool) -> str:
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        return 'unknown_asset'
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if not content_screen.excluded(asset):
        return 'not_blocked'
    if source_retired(asset):
        return 'source_retired'
    previous = {name: asset.pop(name) for name in ('disposition', 'disposition_reason', 'operator_block')
                if name in asset}
    if content_screen.publication_blocked(state, key):
        return 'content_screen'  # The text screen or a series rule still names this file.
    stamp = now()
    asset[content_screen.CLEARANCE] = {'label': label, 'reason': reason, 'at': stamp, 'previous': previous}
    if manual_reason(asset):
        asset[FIELD] = {'count': 0, 'reset_at': stamp}
    # A new evaluation gives a new search. A task settled before the block cannot hide it.
    asset['stage_metadata'] = {**(asset.get('stage_metadata') or {}),
                               'evaluation': 'content-clearance:' + stamp, 'next_at': stamp}
    return _save(catalog, state, 'cleared', apply_changes=apply_changes)


def reset_identification(catalog: Catalog, keys: list[str], *, apply_changes: bool) -> dict[str, Any]:
    """Give exact files in manual treatment three new searches."""
    outcomes: dict[str, list[str]] = {}
    for key in dict.fromkeys(keys):
        outcomes.setdefault(_reset(catalog, key, apply_changes=apply_changes), []).append(key)
    return {'applied': apply_changes, 'counts': {outcome: len(assets) for outcome, assets in outcomes.items()},
            'assets': outcomes}


def _reset(catalog: Catalog, key: str, *, apply_changes: bool) -> str:
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        return 'unknown_asset'
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if content_screen.blocked(state, key):
        return 'content_screen'
    if not manual_reason(asset):
        return 'not_manual'
    if _claimed(catalog, key):
        return 'in_progress'
    stamp = now()
    asset[FIELD] = {'count': 0, 'reset_at': stamp}
    # A new evaluation gives a new work revision. A settled task cannot hide the search.
    asset['stage_metadata'] = {**(asset.get('stage_metadata') or {}),
                               'evaluation': 'identification-reset:' + stamp, 'next_at': stamp}
    return _save(catalog, state, 'reset', apply_changes=apply_changes)


def _approve(catalog: Catalog, row: dict[str, Any], approval: dict[str, str], publications: Publications,
             listed: dict[str, Record], paths: dict[str, str], *, apply_changes: bool) -> str:
    key = row['asset']
    if not HASH.fullmatch(key) or catalog.backend().get('assets', key, media=False) is None:
        return 'unknown_asset'
    state = catalog.result_set('identify', {'assets': [key]}, media=False)
    asset = state['assets'][key]
    if content_screen.blocked(state, key):
        return 'content_screen'
    if approved(asset):
        return 'already_approved'
    # A copy settled as a duplicate of a peer that reading never publishes can take its place.
    selection = asset.get('reader_selection') or {}
    peer = str(selection.get('duplicate_of') or '')
    replaces = bool(peer) and peer not in publications.reserved
    if replaces and not outside_reading_scope(catalog.backend(), peer):
        return 'kept_copy_pending'
    if not replaces and (asset.get('work_result') or {}).get('status') in IDENTIFIED:
        return 'already_identified'
    if key in publications.reserved or (asset.get('admission') or {}).get('status', 'holding') != 'holding':
        return 'already_published'
    from library.admission import eligible_asset
    from library.reading import is_adult_asset
    from library.webtoons import webtoon_origins

    origins = content_screen.linked_origins(state, key)
    valid = {oid: origin for oid, origin in origins.items()
             if origin.get('availability') == 'validated' and origin.get('sha256') == key}
    if not eligible_asset(asset) or not valid:
        return 'not_eligible'
    # A standard name is refused when any origin is adult, even one that is not valid now.
    standard = bool(row['proof'].get('standard'))
    if in_scope(origins if standard else valid) == standard or webtoon_origins(state, key):
        return 'not_standard_source' if standard else 'not_adult_source'
    previous = asset.get('work_result') or {}
    if standard and (is_adult_asset(catalog, asset) or content_screen.adult_fields(asset.get('overrides') or {})
                     or 'adult' in previous.get('field_conflicts', {})):
        return 'adult_classification'
    if _claimed(catalog, key):
        return 'in_progress'
    placement = _place(row, publications, listed)
    if placement.outcome != 'approved':
        if placement.path:
            paths[key] = placement.path
        return placement.outcome
    proof = {**row['proof'], 'family': placement.family, 'approval': approval}
    if replaces:
        proof['replaced_selection'] = asset.pop('reader_selection')
    work: dict[str, Any] = work_fields(proof)
    if row['author']:
        work['author'] = row['author']
    work.update({field: value for field, value in (('summary', row.get('summary')),
                 ('genres', list(filter(None, row.get('genres', []))))) if value})
    asset['work_result'] = {'status': 'identified', 'reason': 'Operator approved the file name',
                            'reason_code': REASON, 'identification_method': METHOD, 'work': work,
                            'field_conflicts': {}, 'candidates': [], 'concordant_candidates': [],
                            'operator_name': proof}
    if content_screen.blocked(state, key):
        return 'content_screen'
    outcome = _save(catalog, state, 'approved', apply_changes=apply_changes)
    if outcome == 'approved':
        _list_record(listed, key, proof, placement.path)
    return outcome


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
    kept = {row['asset']: _kept_asset(catalog, row, publications) for row in duplicates}
    keepers = {value for value in kept.values() if value}
    listed = _listed_before(catalog, rows)
    paths: dict[str, str] = {}
    outcomes: dict[str, list[str]] = {}
    for row in rows:
        if limit is not None and len(outcomes.get('approved', ())) + len(outcomes.get('excluded', ())) >= limit:
            break
        publications = _publications(catalog, publications)
        if 'kept' in row:
            outcome = _exclude(catalog, row, approval, publications, kept[row['asset']], keepers,
                               apply_changes=apply_changes)
        else:
            outcome = _approve(catalog, row, approval, publications, listed, paths, apply_changes=apply_changes)
        outcomes.setdefault(outcome, []).append(row['asset'])
    return {'applied': apply_changes, 'list_sha256': checksum, 'label': label,
            'rows': total, 'selected': len(rows),
            'counts': {outcome: len(assets) for outcome, assets in outcomes.items()},
            'assets': outcomes, 'existing_paths': paths}
