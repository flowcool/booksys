"""Build a retained relocation receipt from synthetic reading files."""
from dataclasses import asdict, replace

from library.primitives import atomic_yaml
from library.readers import sha256
from library.reading import ReadingPublisher
from library.reading_import import moved
from library.reading_relocation import ReadingRelocation, moves_from, snapshot_hash
from reading_journal_fixture import set_publications


def record_move(publisher: ReadingPublisher, issue: str, source: str, target: str, *,
                alias: str = '', adult: bool = False, phase: str = 'complete',
                tag_adult: bool = False) -> None:
    records = publisher.records()
    path = publisher.root / (target if phase == 'complete' else source)
    info = path.stat()
    move = {'asset': records[issue]['asset'], 'issue': issue, 'alias': alias,
            'receipt_sha256': records[issue]['sha256'], 'source': source, 'target': target,
            'file_sha256': sha256(path), 'bytes': info.st_size, 'device': info.st_dev,
            'inode': info.st_ino, 'mtime_ns': info.st_mtime_ns}
    if adult:
        move["tag_adult"] = tag_adult
    plan = {'schema': 2 if adult else 1, 'moves': [move], 'receipts_sha256': snapshot_hash(records)}
    atomic_yaml(ReadingRelocation(publisher, adult=adult).journal,
                {'phase': phase, 'plan': plan, 'sha256': snapshot_hash(plan), 'plan_sha256': snapshot_hash(plan)})
    if phase == 'complete':
        set_publications(publisher, records, moved(publisher, records))


def tag_move(publisher: ReadingPublisher, issue: str, source: str, target: str,
             content: bytes, *, alias: str = '') -> None:
    path = publisher.root / target
    if source != target:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.parent.chmod(0o755)
        path.parent.chmod(0o755)
        (publisher.root / source).rename(path)
    record_move(publisher, issue, source, target, alias=alias, adult=True, tag_adult=True)
    state = ReadingRelocation(publisher, adult=True).state()
    assert state is not None
    move, = moves_from(state['plan'], adult=True)
    path.write_bytes(content)
    info = path.stat()
    tagged = replace(move, file_sha256=sha256(path), bytes=info.st_size, device=info.st_dev,
                     inode=info.st_ino, mtime_ns=info.st_mtime_ns)
    directory = publisher.private / 'reading-adult-files'
    directory.mkdir(mode=0o700, exist_ok=True)
    atomic_yaml(directory / (move.asset + '.yaml'),
                {'move_sha256': snapshot_hash(asdict(move)), 'tagged': asdict(tagged)})
