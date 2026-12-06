"""One-time, exact same-filesystem relocation of published CBZ files."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import stat
import re
from typing import TYPE_CHECKING, Any

import yaml

from library.locking import check_effect
from library.catalog import Catalog
from library.primitives import LibraryError, atomic_yaml, lock, sync_dir, yaml_bytes
from library.readers import sha256
from library.reading_adult import copy_adult, has_adult_rating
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
        state = self.state()
        if state is None or state['phase'] == 'rolled-back':
            return {}
        if state['phase'] != 'complete':
            from library.primitives import LibraryLockBusy
            raise LibraryLockBusy('Reading relocation is in progress')
        return {move.issue: (move.target, move.alias) for move in self.verify_plan(state['plan'], records)
                if not move.in_place}

    def verify_plan(self, plan: dict[str, Any], records: dict[str, Record]) -> list[Move]:
        moves = moves_from(plan, adult=self.adult)
        previous = self.previous_locations(records)
        folders: dict[str, str] = {}
        series: dict[str, str] = {}
        if self.adult:
            for key, receipt in records.items():
                path, alias = previous.get(key, (receipt['target'], ''))
                parent = Path(path).parent
                if parent.parts[0] == ADULT_ROOT and parent.name != ONE_SHOTS:
                    folders[path_key(str(parent))] = (alias or key).partition(':')[0]
        for move in moves:
            row = records.get(move.issue)
            if (row is None or row['asset'] != move.asset or row['pending']
                    or previous.get(move.issue, (row['target'], ''))[0] != move.source
                    or row['sha256'] != move.receipt_sha256):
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

    def previous_locations(self, records: dict[str, Record]) -> dict[str, tuple[str, str]]:
        return ReadingRelocation(self.publisher, cache=self._cache).locations(records) if self.adult else {}

    def inventory(self, catalogue: Catalog) -> dict[str, Any]:
        from library.reading import describe_asset, is_adult_asset
        from library.reading_names import qualified_names

        self.publisher.guard()
        if self.state() is not None:
            raise LibraryError('An exact relocation is already recorded')
        records = self.publisher.records()
        previous = self.previous_locations(records)
        proofs = {} if self.adult else qualified_names()
        managed = {previous.get(key, (row['target'], ''))[0] for key, row in records.items()}
        adult_folders = {path_key(str(Path(path).parent)): (previous.get(key, ('', ''))[1] or key).partition(':')[0]
                         for key, row in records.items() if (path := row['target']).startswith(ADULT_ROOT + '/')}
        physical: set[str] = set()
        for name in FAMILY_ROOTS.values():
            root = self.publisher.root / name
            if not self.exists(root):
                continue
            self.publisher.directory(root)
            for series in root.iterdir():
                if series.is_symlink() or not series.is_dir():
                    physical.add(series.relative_to(self.publisher.root).as_posix())
                    continue
                physical.update(path.relative_to(self.publisher.root).as_posix()
                                for path in series.iterdir() if path.suffix.casefold() == '.cbz')
        occupied = {path_key(name) for name in physical | managed}
        moves: list[Move] = []
        held: list[dict[str, str]] = []
        unchanged: list[str] = []
        for key, row in records.items():
            current, prior_alias = previous.get(key, (row['target'], ''))
            source = self.publisher.root / current
            try:
                if row['pending'] and not self.adult:
                    raise LibraryError('Publication receipt is pending')
                asset = catalogue.backend().get('assets', row['asset'], media=False)
                if asset is None:
                    raise LibraryError('Accepted catalogue evidence is missing')
                if self.adult and not is_adult_asset(catalogue, asset):
                    continue
                if row['pending']:
                    raise LibraryError('Publication receipt is pending')
                self.collision(source)
                for directory in (source.parent.parent, source.parent):
                    self.publisher.directory(directory)
                info = source.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise LibraryError('Reading source is not a regular file')
                tag_adult = False
                if self.adult:
                    source_root = Path(current).parts[0]
                    tag_adult = not has_adult_rating(source)
                    if source_root == ADULT_ROOT or (source_root == FAMILY_ROOTS['Periodical'] and not tag_adult):
                        if tag_adult:
                            raise LibraryError('Adult reading CBZ has no exact adult rating')
                        unchanged.append(current)
                        continue
                    target = current if source_root == FAMILY_ROOTS['Periodical'] else adult_relocation_target(current)
                    alias = prior_alias
                else:
                    book = describe_asset(catalogue, row['asset'], asset, allow_integrals=True,
                                          allow_catalogue_one_shots=True, proofs=proofs)
                    if key not in (book.issue_key, book.legacy_issue_key):
                        raise LibraryError('Current work does not match the immutable issue reservation')
                    reading_name = book.naming()
                    if Path(current).parts[0] != ADULT_ROOT:
                        reading_name = replace(reading_name, adult=False)
                    target = reading_name.target()
                    if Path(current).parts[0] != Path(target).parts[0]:
                        raise LibraryError('Use the adult relocation for a root change')
                    alias = book.issue_key if key != book.issue_key else ''
                self.collision(self.publisher.root / target)
                if current == target and not tag_adult:
                    if alias:
                        raise LibraryError('An alias without a move requires separate review')
                    unchanged.append(current)
                    continue
                if current != target and (path_key(target) in occupied or self.exists(self.publisher.root / target)):
                    raise LibraryError('Destination is already occupied or reserved')
                folder = Path(target).parent
                run = (alias or key).partition(':')[0]
                if self.adult and current != target and folder.name != ONE_SHOTS:
                    if adult_folders.get(path_key(str(folder)), run) != run:
                        raise LibraryError('Relocation series would share one folder')
                move = Move(row['asset'], key, alias, row['sha256'], current, target,
                            sha256(source), info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns,
                            tag_adult)
                self.file(source, move)
                moves.append(move)
            except (LibraryError, OSError) as exc:
                held.append({'asset': row['asset'], 'source': current, 'reason': str(exc)})
        by_target = Counter(path_key(move.target) for move in moves)
        aliases = Counter(move.alias for move in moves if move.alias)
        folders: dict[str, set[str]] = defaultdict(set)
        runs: dict[str, set[str]] = defaultdict(set)
        for move in moves:
            if move.in_place:
                continue
            run = (move.alias or move.issue).partition(':')[0]
            folder = Path(move.target).parent
            if folder.name != '_oneshots':
                folders[path_key(str(folder))].add(run)
            runs[run].add(path_key(str(folder)))
        blocked: dict[str, str] = {}
        for move in moves:
            run = (move.alias or move.issue).partition(':')[0]
            folder_key = path_key(str(Path(move.target).parent))
            if by_target[path_key(move.target)] != 1:
                reason = 'Planned target collision'
            elif move.alias and (move.alias in records or aliases[move.alias] > 1):
                reason = 'Relocation alias is already reserved'
            elif len(folders[folder_key]) > 1 or len(runs[run]) > 1:
                reason = 'Relocation series folder conflict'
            else:
                continue
            blocked[move.issue] = reason
        # A conflicting issue can leave the rest of its run split. Hold the
        # complete connected run/folder group, except the shared one-shot root.
        while True:
            blocked_runs = {(move.alias or move.issue).partition(':')[0]
                            for move in moves if move.issue in blocked}
            blocked_folders = {path_key(str(Path(move.target).parent)) for move in moves
                               if move.issue in blocked and Path(move.target).parent.name != '_oneshots'}
            additions = {move.issue for move in moves if move.issue not in blocked and (
                (move.alias or move.issue).partition(':')[0] in blocked_runs
                or path_key(str(Path(move.target).parent)) in blocked_folders)}
            if not additions:
                break
            blocked.update(dict.fromkeys(additions, 'Relocation series folder conflict'))
        unique = []
        for move in moves:
            if held_reason := blocked.get(move.issue):
                held.append({'asset': move.asset, 'source': move.source, 'reason': held_reason})
            else:
                entry = asdict(move)
                if not self.adult:
                    del entry['tag_adult']
                unique.append(entry)
        plan = {'schema': 2 if self.adult else 1, 'moves': unique, 'receipts_sha256': snapshot_hash(records)}
        if unique:
            self.verify_plan(plan, records)
        if (self.state() is not None or self.publisher.records() != records
                or self.previous_locations(records) != previous):
            raise LibraryError('Reading receipts changed during the relocation inventory')
        return {'plan': plan, 'held': held, 'unchanged': unchanged, 'unmanaged': sorted(physical - managed),
                'payload_copy_bytes': sum(entry['bytes'] for entry in unique if entry.get('tag_adult'))}

    def file(self, path: Path, move: Move) -> os.stat_result:
        for directory in (path.parent.parent, path.parent):
            self.publisher.directory(directory)
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode)
                or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    move.device, move.inode, move.bytes, move.mtime_ns)
                or sha256(path) != move.file_sha256):
            raise LibraryError('Relocation file differs from its approved current bytes')
        after = path.lstat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise LibraryError('Relocation file changed while being checked')
        return after

    @staticmethod
    def exists(path: Path) -> bool:
        return os.path.lexists(path)

    def collision(self, path: Path) -> None:
        for candidate in (path.parent.parent, path.parent, path):
            if candidate.parent.is_symlink():
                raise LibraryError('Symlink in reading destination')
            if candidate.parent.is_dir():
                matches = [item for item in candidate.parent.iterdir()
                           if path_key(item.name) == path_key(candidate.name)]
                if any(match.name != candidate.name for match in matches):
                    raise LibraryError('Relocation would create a case or Unicode collision')

    def move(self, move: Move, *, rollback: bool) -> None:
        self.publisher.guard()
        source, target = (self.publisher.root / name for name in (move.source, move.target))
        if rollback:
            source, target = target, source
        if move.tag_adult:
            retained, tagged, _ = self.tag_paths(move)
            if move.in_place:
                tagged_now = self.in_place_tagged(move)
                if rollback:
                    if tagged_now:
                        self.replace_tag(retained, target, self.tag_proof(move), move)
                    unfinished = tagged.with_suffix('.tagged.swap')
                    if self.exists(unfinished):
                        self.remove(unfinished, self.tag_proof(move))
                elif not tagged_now:
                    self.transfer(source, retained, move, keep_source=True)
                    self.replace_tag(tagged, target, move, self.prepare_tag(move))
                if self.exists(retained):
                    sync_dir(retained.parent)
                sync_dir(target.parent)
                return
            if rollback:
                if self.exists(retained):
                    self.transfer(retained, target, move, keep_source=True)
                self.file(target, move)
                if self.exists(source):
                    self.remove(source, self.tag_proof(move))
            else:
                self.transfer(source, retained, move, keep_source=True)
                tagged_move = self.prepare_tag(move)
                self.transfer(tagged, target, tagged_move, keep_source=True)
                if self.exists(source):
                    self.remove(source, move)
            return
        self.transfer(source, target, move)

    def in_place_tagged(self, move: Move) -> bool:
        path = self.publisher.root / move.source
        if path.lstat().st_ino == move.inode:
            self.file(path, move)
            return False
        self.file(path, self.tag_proof(move))
        retained, _, _ = self.tag_paths(move)
        self.file(retained, move)
        return True

    def replace_tag(self, source: Path, target: Path, current: Move, replacement: Move) -> None:
        # Keep the journal files and atomically replace the reader-facing name.
        staging = source.with_suffix(source.suffix + '.swap')
        self.transfer(source, staging, replacement, keep_source=True)
        self.file(target, current)
        check_effect()
        os.replace(staging, target)
        self.file(target, replacement)

    def transfer(self, source: Path, target: Path, move: Move, *, keep_source: bool = False) -> None:
        self.collision(target)
        has_source, has_target = self.exists(source), self.exists(target)
        if has_target:
            self.file(target, move)
            if not has_source:
                sync_dir(target.parent)
                if source.parent.is_dir():
                    sync_dir(source.parent)
                return
            self.file(source, move)
            if not source.samefile(target):
                raise LibraryError('Relocation target contains a different file')
        elif has_source:
            source_stat = self.file(source, move)
            for directory in (target.parent.parent, target.parent):
                self.publisher.directory(directory, create=True)
            if target.parent.stat().st_dev != source_stat.st_dev:
                raise LibraryError('Relocation requires one filesystem')
            check_effect()
            try:
                os.link(source, target, follow_symlinks=False)
            except FileExistsError as exc:
                raise LibraryError('Relocation target already exists') from exc
            self.file(target, move)
            if not source.samefile(target):
                raise LibraryError('Relocation link differs from the source')
        else:
            raise LibraryError('Relocation cannot find either exact file location')
        sync_dir(target.parent)
        if not source.samefile(target) or target.lstat().st_ino != move.inode:
            raise LibraryError('Relocation link changed before removing its other name')
        if not keep_source:
            check_effect()
            source.unlink()
            sync_dir(source.parent)

    def remove(self, path: Path, move: Move) -> None:
        self.file(path, move)
        check_effect()
        path.unlink()
        sync_dir(path.parent)

    def tag_paths(self, move: Move) -> tuple[Path, Path, Path]:
        directory = self.publisher.private / 'reading-adult-files'
        return (directory / (move.asset + '.original'), directory / (move.asset + '.tagged'),
                directory / (move.asset + '.yaml'))

    def tag_proof(self, move: Move) -> Move:
        _, _, proof = self.tag_paths(move)
        self.publisher.directory(proof.parent)
        self.publisher.check_file(proof)
        with proof.open('rb') as stream:
            raw = stream.read(4097)
        try:
            data = yaml.safe_load(raw) if len(raw) <= 4096 else None
        except (yaml.YAMLError, RecursionError) as exc:
            raise LibraryError('Invalid adult rating proof') from exc
        if (not isinstance(data, dict) or set(data) != {'move_sha256', 'tagged'}
                or not isinstance(data['tagged'], dict) or data['move_sha256'] != snapshot_hash(asdict(move))):
            raise LibraryError('Adult rating proof differs from the approved move')
        tagged = Move.parse(data['tagged'], adult=True)
        if replace(tagged, file_sha256=move.file_sha256, bytes=move.bytes, device=move.device,
                   inode=move.inode, mtime_ns=move.mtime_ns) != move:
            raise LibraryError('Adult rating proof differs from the approved move')
        return tagged

    def prepare_tag(self, move: Move) -> Move:
        retained, tagged, proof = self.tag_paths(move)
        if self.exists(proof):
            return self.tag_proof(move)
        # A previous attempt can stop before the new file is recorded. No
        # reader-facing link can exist yet in that case.
        if self.exists(tagged):
            self.publisher.check_file(tagged)
            check_effect()
            tagged.unlink()
        temporary = tagged.with_suffix('.part')
        if self.exists(temporary):
            self.publisher.check_file(temporary)
            check_effect()
            temporary.unlink()
        check_effect()
        with retained.open('rb') as source, temporary.open('xb') as destination:
            copy_adult(source, destination)
            destination.flush()
            os.fsync(destination.fileno())
        self.file(retained, move)
        if not has_adult_rating(temporary):
            raise LibraryError('Prepared adult CBZ has no exact adult rating')
        check_effect()
        os.rename(temporary, tagged)
        sync_dir(tagged.parent)
        info = tagged.lstat()
        tagged_move = replace(move, file_sha256=sha256(tagged), bytes=info.st_size, device=info.st_dev,
                              inode=info.st_ino, mtime_ns=info.st_mtime_ns)
        atomic_yaml(proof, {'move_sha256': snapshot_hash(asdict(move)), 'tagged': asdict(tagged_move)},
                    max_bytes=4096, exclusive=True)
        return tagged_move

    def verify_files(self, move: Move) -> None:
        old, new = (self.publisher.root / name for name in (move.source, move.target))
        self.collision(old)
        self.collision(new)
        originals = [old]
        if move.tag_adult:
            retained, tagged, proof = self.tag_paths(move)
            originals.append(retained)
            if self.exists(proof):
                self.file(tagged, self.tag_proof(move))
            if move.in_place:
                if self.exists(retained):
                    self.file(retained, move)
                self.in_place_tagged(move)
                return
            if self.exists(new):
                self.file(new, self.tag_proof(move))
        else:
            originals.append(new)
        existing = [path for path in originals if self.exists(path)]
        if not existing:
            raise LibraryError('Relocation cannot find either exact file location')
        for path in existing:
            self.file(path, move)

    def run(self, plan: dict[str, Any], digest: str, action: str) -> dict[str, Any]:
        if action not in ('preview', 'apply', 'rollback'):
            raise LibraryError('Invalid reading relocation action')
        with lock(self.publisher.state / 'reading-copy.lock', blocking=False):
            self.publisher.guard()
            records = self.publisher.records()
            moves = self.verify_plan(plan, records)
            state = self.state()
            if not self.adult and action != 'preview':
                adult_state = ReadingRelocation(self.publisher, adult=True).state()
                if adult_state is not None and adult_state['phase'] != 'rolled-back':
                    raise LibraryError('Roll back the adult relocation before changing the earlier relocation')
            if state is not None and (state['sha256'] != digest or state['plan'] != plan):
                raise LibraryError('Another exact reading relocation plan is recorded')
            starts = state is None or (state['phase'], action) in (('rolled-back', 'apply'), ('complete', 'rollback'))
            if starts and plan['receipts_sha256'] != snapshot_hash(records):
                raise LibraryError('Reading receipts changed since the approved inventory')
            if action == 'preview' or state is None:
                for move in moves:
                    source, target = (self.publisher.root / name for name in (move.source, move.target))
                    moved = state is not None and state['phase'] == 'complete'
                    if moved:
                        source, target = target, source
                    if state is not None and state['phase'] in ('moving', 'rolling-back'):
                        raise LibraryError('Resume the recorded relocation before preview')
                    self.collision(target)
                    if move.in_place and moved:
                        if not self.in_place_tagged(move):
                            raise LibraryError('Adult rating update differs from the completed journal')
                    else:
                        self.file(source, self.tag_proof(move) if move.tag_adult and moved else move)
                    if self.adult:
                        expected_rating = moved or not move.tag_adult
                        if has_adult_rating(source) != expected_rating:
                            raise LibraryError('Adult rating differs from the approved move')
                    if not move.in_place and self.exists(target):
                        raise LibraryError('Relocation target already exists')
                if action == 'preview':
                    return {'status': 'verified', 'moves': len(moves), 'sha256': digest}
                if action == 'rollback':
                    raise LibraryError('Relocation has not started')
                self.publisher.directory(self.publisher.private)
            rollback = action == 'rollback'
            if state is not None and state['phase'] == ('rolled-back' if rollback else 'complete'):
                for move in moves:
                    old, new = (self.publisher.root / name for name in (move.source, move.target))
                    source, target = (new, old) if rollback else (old, new)
                    self.collision(target)
                    if move.in_place and not rollback:
                        if not self.in_place_tagged(move):
                            raise LibraryError('Adult rating update differs from the completed journal')
                    else:
                        self.file(target, self.tag_proof(move) if move.tag_adult and not rollback else move)
                    if not move.in_place and self.exists(source):
                        raise LibraryError('Completed relocation has an unexpected source file')
                return {'status': state['phase'], 'moves': len(moves), 'sha256': digest}
            if state is not None and state['phase'] == 'rolling-back' and not rollback:
                raise LibraryError('Finish the recorded rollback before moving forward')
            # Validate the whole approved set before the next write, even on restart.
            for move in moves:
                self.verify_files(move)
            status = {'phase': 'rolling-back' if rollback else 'moving', 'plan': plan, 'sha256': digest,
                      'plan_sha256': snapshot_hash(plan)}
            # The rollback phase has the longest serialized phase name.
            if len(yaml_bytes({**status, 'phase': 'rolling-back'})) > MAX_PLAN_BYTES:
                raise LibraryError('Relocation journal exceeds its size limit')
            atomic_yaml(self.journal, status, max_bytes=MAX_PLAN_BYTES)
            for move in reversed(moves) if rollback else moves:
                self.move(move, rollback=rollback)
            status['phase'] = 'rolled-back' if rollback else 'complete'
            atomic_yaml(self.journal, status, max_bytes=MAX_PLAN_BYTES)
            return {'status': status['phase'], 'moves': len(moves), 'sha256': digest}


def main() -> None:
    from library.reading import configured

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--adult', action='store_true', help='reclassify confirmed adult reading copies')
    parser.add_argument('action', choices=('inventory', 'preview', 'apply', 'rollback'))
    parser.add_argument('manifest', type=Path, nargs='?')
    parser.add_argument('sha256', nargs='?')
    args = parser.parse_args()
    publisher = configured(args.state)
    if publisher is None:
        parser.error('Reading publication must be configured')
    relocation = ReadingRelocation(publisher, adult=args.adult)
    if args.action == 'inventory':
        try:
            print(json.dumps(relocation.inventory(Catalog(args.state)), ensure_ascii=False))
        except (LibraryError, OSError, ValueError) as exc:
            parser.exit(1, str(exc) + '\n')
        return
    if args.manifest is None or args.sha256 is None:
        parser.error('Supply the approved manifest and its SHA-256')
    if args.action in ('apply', 'rollback') and not publisher.paused:
        parser.error('Pause reading publication before changing paths')
    with args.manifest.open('rb') as stream:
        raw = stream.read(MAX_PLAN_BYTES + 1)
    if len(raw) > MAX_PLAN_BYTES or hashlib.sha256(raw).hexdigest() != args.sha256:
        parser.error('Relocation manifest digest or size differs')
    try:
        result = relocation.run(json.loads(raw), args.sha256, args.action)
    except (LibraryError, OSError, ValueError) as exc:
        parser.exit(1, str(exc) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
