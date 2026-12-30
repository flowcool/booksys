"""Read retained relocation maps for published CBZ files."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from library.primitives import LibraryError, LibraryLockBusy
from library.reading_journal import JournalCache, read_journal
from library.reading_names import ADULT_ROOT, FAMILY_ROOTS, ONE_SHOTS, adult_relocation_target, path_key

if TYPE_CHECKING:
    from library.reading import ReadingPublisher, Record

MAX_PLAN_BYTES = 4 * 1024**2


def snapshot_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Move:
    asset: str
    issue: str
    alias: str
    receipt_sha256: str
    source: str
    target: str
    file_sha256: str
    bytes: int
    device: int
    inode: int
    mtime_ns: int
    tag_adult: bool = False

    @property
    def in_place(self) -> bool:
        return self.source == self.target

    @classmethod
    def parse(cls, raw: dict[str, Any], *, adult: bool = False) -> Move:
        from library.reading import HASH

        fields = set(cls.__dataclass_fields__) - (set() if adult else {'tag_adult'})
        if (set(raw) not in (fields, set(cls.__dataclass_fields__))
                or type(raw.get('tag_adult', False)) is not bool
                or (not adult and raw.get('tag_adult'))
                or any(type(raw[k]) is not int or raw[k] <= 0 for k in ('bytes', 'device', 'inode', 'mtime_ns'))):
            raise LibraryError('Invalid reading relocation entry')
        for field in ('asset', 'receipt_sha256', 'file_sha256'):
            if not isinstance(raw[field], str) or not HASH.fullmatch(raw[field]):
                raise LibraryError('Invalid reading relocation hash')
        for field in ('issue', 'alias'):
            if not isinstance(raw[field], str) or (
                    (field == 'issue' or raw[field]) and not re.fullmatch('[0-9a-f]{64}:[0-9a-f]{64}', raw[field])):
                raise LibraryError('Invalid reading relocation issue reservation')
        for field in ('source', 'target'):
            text = raw[field]
            if not isinstance(text, str):
                raise LibraryError('Invalid reading relocation path')
            path = Path(text)
            if (path.is_absolute() or path.as_posix() != text or len(path.parts) != 3
                    or path.parts[0] not in FAMILY_ROOTS.values()
                    or '..' in path.parts or path.suffix != '.cbz'
                    or any(part.startswith('.') for part in path.parts)):
                raise LibraryError('Invalid reading relocation path')
        source_root, target_root = (Path(raw[field]).parts[0] for field in ('source', 'target'))
        if adult and source_root == FAMILY_ROOTS['Periodical']:
            if raw['source'] != raw['target'] or not raw.get('tag_adult') or raw['alias'] == raw['issue']:
                raise LibraryError('Adult periodical relocation requires an in-place rating update')
            return cls(**raw)
        if path_key(raw['source']) == path_key(raw['target']):
            raise LibraryError('Relocation paths must be distinct')
        valid_roots = (source_root != ADULT_ROOT and target_root == ADULT_ROOT if adult
                       else source_root == target_root)
        if not valid_roots or raw['alias'] == raw['issue']:
            raise LibraryError('Relocation cannot change the approved library root or repeat its reservation')
        if adult and raw['target'] != adult_relocation_target(raw['source']):
            raise LibraryError('Adult relocation target differs from the approved reading name')
        return cls(**raw)


def moves_from(data: Any, *, adult: bool = False) -> list[Move]:
    if (not isinstance(data, dict) or set(data) != {'schema', 'moves', 'receipts_sha256'}
            or data['schema'] != (2 if adult else 1) or not isinstance(data['receipts_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', data['receipts_sha256'])):
        raise LibraryError('Invalid reading relocation plan')
    if not isinstance(data['moves'], list) or not data['moves'] or any(not isinstance(x, dict) for x in data['moves']):
        raise LibraryError('Reading relocation requires exact entries')
    moves = [Move.parse(raw, adult=adult) for raw in data['moves']]
    names = [path_key(move.source) for move in moves] + [path_key(move.target) for move in moves if not move.in_place]
    aliases = [move.alias for move in moves if move.alias]
    if (len(set(names)) != len(names) or len({move.asset for move in moves}) != len(moves)
            or len({move.issue for move in moves}) != len(moves) or len(set(aliases)) != len(aliases)):
        raise LibraryError('Reading relocation has overlapping paths or assets')
    return moves


class ReadingRelocation:
    def __init__(self, publisher: ReadingPublisher, *, adult: bool = False,
                 cache: JournalCache | None = None) -> None:
        self.publisher = publisher
        self.adult = adult
        self._cache = cache
        self.journal = publisher.private / ('reading-adult-relocation.yaml' if adult else 'reading-relocation.yaml')

    def state(self) -> dict[str, Any] | None:
        if not self.journal.exists() and not self.journal.is_symlink():
            return None
        self.publisher.directory(self.publisher.private)
        self.publisher.check_file(self.journal)
        return read_journal(self.journal, MAX_PLAN_BYTES, 'Invalid reading relocation journal',
                            self._validate_state, self._cache)

    @staticmethod
    def _validate_state(state: object) -> dict[str, Any]:
        if (not isinstance(state, dict) or set(state) != {'phase', 'plan', 'sha256', 'plan_sha256'}
                or state['phase'] not in ('moving', 'complete', 'rolling-back', 'rolled-back')
                or state['plan_sha256'] != snapshot_hash(state['plan'])):
            raise LibraryError('Invalid reading relocation journal')
        return state

    def locations(self, records: dict[str, Record]) -> dict[str, tuple[str, str]]:
        return self._locations(records, None)

    @classmethod
    def combined(cls, publisher: ReadingPublisher, records: dict[str, Record],
                 cache: JournalCache | None) -> dict[str, tuple[str, str]]:
        # Only this call can reuse the checked map for this exact set of receipts.
        previous = cls(publisher, cache=cache).locations(records)
        adult = cls(publisher, adult=True, cache=cache)._locations(records, previous)
        previous.update(adult)
        return previous

    def _locations(self, records: dict[str, Record],
                   previous: dict[str, tuple[str, str]] | None) -> dict[str, tuple[str, str]]:
        state = self.state()
        if state is None or state['phase'] == 'rolled-back':
            return {}
        if state['phase'] != 'complete':
            raise LibraryLockBusy('Reading relocation is in progress')
        return {move.issue: (move.target, move.alias) for move in self._verify_plan(state['plan'], records, previous)
                if not move.in_place}

    def verify_plan(self, plan: dict[str, Any], records: dict[str, Record]) -> list[Move]:
        return self._verify_plan(plan, records, None)

    def _verify_plan(self, plan: dict[str, Any], records: dict[str, Record],
                     previous: dict[str, tuple[str, str]] | None) -> list[Move]:
        moves = moves_from(plan, adult=self.adult)
        if previous is None:
            previous = ReadingRelocation(self.publisher, cache=self._cache).locations(records) if self.adult else {}
        folders: dict[str, str] = {}
        series: dict[str, str] = {}
        if self.adult:
            for key, receipt in records.items():
                path, alias = previous.get(key, (receipt['target'], ''))
                parent = Path(path).parent
                if parent.parts[0] == ADULT_ROOT and parent.name != ONE_SHOTS:
                    folders[path_key(str(parent))] = (alias or key).partition(':')[0]
        for move in moves:
            # The plan's hashes describe the files and receipts at relocation time.
            # Only the publication journal owns the current file digest.
            row = records.get(move.issue)
            if (row is None or row['asset'] != move.asset or row['pending']
                    or previous.get(move.issue, (row['target'], ''))[0] != move.source):
                raise LibraryError('Relocation does not match the finalized publication receipt')
            if move.alias in records or (self.adult and move.alias != previous.get(move.issue, ('', ''))[1]):
                raise LibraryError('Relocation alias is already reserved')
            if move.in_place:
                continue
            series_key = (move.alias or move.issue).partition(':')[0]
            folder = path_key(Path(move.target).parent.as_posix())
            if Path(move.target).parent.name != '_oneshots' and folders.setdefault(folder, series_key) != series_key:
                raise LibraryError('Relocation series would share one folder')
            if series.setdefault(series_key, folder) != folder:
                raise LibraryError('Relocation series has conflicting folders')
        old_targets: dict[str, set[str]] = defaultdict(set)
        for key, row in records.items():
            old_targets[path_key(row['target'])].add(key)
        for key, (target, _) in previous.items():
            old_targets[path_key(target)].add(key)
        if any(old_targets[path_key(move.target)] - ({move.issue} if move.in_place else set()) for move in moves):
            raise LibraryError('Relocation target is reserved by a publication')
        return moves

    def collision(self, path: Path) -> None:
        for candidate in (path.parent.parent, path.parent, path):
            if candidate.parent.is_symlink():
                raise LibraryError('Symlink in reading destination')
            if candidate.parent.is_dir():
                matches = [item for item in candidate.parent.iterdir()
                           if path_key(item.name) == path_key(candidate.name)]
                if any(match.name != candidate.name for match in matches):
                    raise LibraryError('Relocation would create a case or Unicode collision')
