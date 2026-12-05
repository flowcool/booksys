"""One-time, exact same-filesystem relocation of published CBZ files."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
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
from library.reading_names import FAMILY_ROOTS, path_key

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

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Move:
        from library.reading import HASH

        if (set(raw) != set(cls.__dataclass_fields__)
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
        if path_key(raw['source']) == path_key(raw['target']):
            raise LibraryError('Relocation paths must be distinct')
        if Path(raw['source']).parts[0] != Path(raw['target']).parts[0] or raw['alias'] == raw['issue']:
            raise LibraryError('Relocation cannot change the approved library root or repeat its reservation')
        return cls(**raw)


def moves_from(data: Any) -> list[Move]:
    if (not isinstance(data, dict) or set(data) != {'schema', 'moves', 'receipts_sha256'}
            or data['schema'] != 1 or not isinstance(data['receipts_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', data['receipts_sha256'])):
        raise LibraryError('Invalid reading relocation plan')
    if not isinstance(data['moves'], list) or not data['moves'] or any(not isinstance(x, dict) for x in data['moves']):
        raise LibraryError('Reading relocation requires exact entries')
    moves = [Move.parse(raw) for raw in data['moves']]
    names = {path_key(name) for move in moves for name in (move.source, move.target)}
    aliases = [move.alias for move in moves if move.alias]
    if (len(names) != 2 * len(moves) or len({move.asset for move in moves}) != len(moves)
            or len({move.issue for move in moves}) != len(moves) or len(set(aliases)) != len(aliases)):
        raise LibraryError('Reading relocation has overlapping paths or assets')
    return moves


class ReadingRelocation:
    def __init__(self, publisher: ReadingPublisher) -> None:
        self.publisher = publisher
        self.journal = publisher.private / 'reading-relocation.yaml'

    def state(self) -> dict[str, Any] | None:
        if not self.journal.exists() and not self.journal.is_symlink():
            return None
        self.publisher.directory(self.publisher.private)
        self.publisher.check_file(self.journal)
        with self.journal.open('rb') as stream:
            raw = stream.read(MAX_PLAN_BYTES + 1)
        try:
            state = yaml.safe_load(raw) if len(raw) <= MAX_PLAN_BYTES else None
        except (yaml.YAMLError, RecursionError) as exc:
            raise LibraryError('Invalid reading relocation journal') from exc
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
        return {move.issue: (move.target, move.alias) for move in self.verify_plan(state['plan'], records)}

    def verify_plan(self, plan: dict[str, Any], records: dict[str, Record]) -> list[Move]:
        moves = moves_from(plan)
        folders: dict[str, str] = {}
        series: dict[str, str] = {}
        for move in moves:
            row = records.get(move.issue)
            if (row is None or row['asset'] != move.asset or row['pending'] or row['target'] != move.source
                    or row['sha256'] != move.receipt_sha256):
                raise LibraryError('Relocation does not match the finalized publication receipt')
            if move.alias in records:
                raise LibraryError('Relocation alias is already reserved')
            series_key = (move.alias or move.issue).partition(':')[0]
            folder = path_key(Path(move.target).parent.as_posix())
            if Path(move.target).parent.name != '_oneshots' and folders.setdefault(folder, series_key) != series_key:
                raise LibraryError('Relocation series would share one folder')
            if series.setdefault(series_key, folder) != folder:
                raise LibraryError('Relocation series has conflicting folders')
        old_targets = {path_key(row['target']) for row in records.values()}
        if any(path_key(move.target) in old_targets for move in moves):
            raise LibraryError('Relocation target is reserved by a publication')
        return moves

    def inventory(self, catalogue: Catalog) -> dict[str, Any]:
        from library.reading import describe_asset
        from library.reading_names import qualified_names

        self.publisher.guard()
        if self.state() is not None:
            raise LibraryError('An exact relocation is already recorded')
        records = self.publisher.records()
        proofs = qualified_names()
        managed = {row['target'] for row in records.values()}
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
            source = self.publisher.root / row['target']
            try:
                if row['pending']:
                    raise LibraryError('Publication receipt is pending')
                asset = catalogue.backend().get('assets', row['asset'], media=False)
                if asset is None:
                    raise LibraryError('Accepted catalogue evidence is missing')
                book = describe_asset(catalogue, row['asset'], asset, allow_integrals=True,
                                      allow_catalogue_one_shots=True, proofs=proofs)
                if key not in (book.issue_key, book.legacy_issue_key):
                    raise LibraryError('Current work does not match the immutable issue reservation')
                target = book.naming().target()
                self.collision(source)
                self.collision(self.publisher.root / target)
                for directory in (source.parent.parent, source.parent):
                    self.publisher.directory(directory)
                info = source.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise LibraryError('Reading source is not a regular file')
                if row['target'] == target:
                    if book.issue_key != key:
                        raise LibraryError('An alias without a move requires separate review')
                    unchanged.append(row['target'])
                    continue
                if path_key(target) in occupied or self.exists(self.publisher.root / target):
                    raise LibraryError('Destination is already occupied or reserved')
                move = Move(row['asset'], key, book.issue_key if key != book.issue_key else '',
                            row['sha256'], row['target'], target, sha256(source), info.st_size,
                            info.st_dev, info.st_ino, info.st_mtime_ns)
                self.file(source, move)
                moves.append(move)
            except (LibraryError, OSError) as exc:
                held.append({'asset': row['asset'], 'source': row['target'], 'reason': str(exc)})
        by_target = Counter(path_key(move.target) for move in moves)
        aliases = Counter(move.alias for move in moves if move.alias)
        folders: dict[str, set[str]] = defaultdict(set)
        runs: dict[str, set[str]] = defaultdict(set)
        for move in moves:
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
                unique.append(asdict(move))
        plan = {'schema': 1, 'moves': unique, 'receipts_sha256': snapshot_hash(records)}
        if unique:
            self.verify_plan(plan, records)
        if self.state() is not None or self.publisher.records() != records:
            raise LibraryError('Reading receipts changed during the relocation inventory')
        return {'plan': plan, 'held': held, 'unchanged': unchanged, 'unmanaged': sorted(physical - managed),
                'payload_copy_bytes': 0}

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
        check_effect()
        source.unlink()
        sync_dir(source.parent)

    def run(self, plan: dict[str, Any], digest: str, action: str) -> dict[str, Any]:
        if action not in ('preview', 'apply', 'rollback'):
            raise LibraryError('Invalid reading relocation action')
        with lock(self.publisher.state / 'reading-copy.lock', blocking=False):
            self.publisher.guard()
            records = self.publisher.records()
            moves = self.verify_plan(plan, records)
            state = self.state()
            if state is not None and (state['sha256'] != digest or state['plan'] != plan):
                raise LibraryError('Another exact reading relocation plan is recorded')
            starts = state is None or (state['phase'], action) in (('rolled-back', 'apply'), ('complete', 'rollback'))
            if starts and plan['receipts_sha256'] != snapshot_hash(records):
                raise LibraryError('Reading receipts changed since the approved inventory')
            if action == 'preview' or state is None:
                for move in moves:
                    source, target = (self.publisher.root / name for name in (move.source, move.target))
                    if state is not None and state['phase'] == 'complete':
                        source, target = target, source
                    if state is not None and state['phase'] in ('moving', 'rolling-back'):
                        raise LibraryError('Resume the recorded relocation before preview')
                    self.collision(target)
                    self.file(source, move)
                    if self.exists(target):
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
                    self.file(target, move)
                    if self.exists(source):
                        raise LibraryError('Completed relocation has an unexpected source file')
                return {'status': state['phase'], 'moves': len(moves), 'sha256': digest}
            if state is not None and state['phase'] == 'rolling-back' and not rollback:
                raise LibraryError('Finish the recorded rollback before moving forward')
            # Validate the whole approved set before the next write, even on restart.
            for move in moves:
                old, new = (self.publisher.root / name for name in (move.source, move.target))
                self.collision(old)
                self.collision(new)
                existing = [path for path in (old, new) if self.exists(path)]
                if not existing:
                    raise LibraryError('Relocation cannot find either exact file location')
                for path in existing:
                    self.file(path, move)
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
    parser.add_argument('action', choices=('inventory', 'preview', 'apply', 'rollback'))
    parser.add_argument('manifest', type=Path, nargs='?')
    parser.add_argument('sha256', nargs='?')
    args = parser.parse_args()
    publisher = configured(args.state)
    if publisher is None:
        parser.error('Reading publication must be configured')
    relocation = ReadingRelocation(publisher)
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
